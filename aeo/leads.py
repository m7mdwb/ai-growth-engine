"""Lead engine: enrich, disqualify, reconcile, score, route, then draft a first message.

Rules decide and the model writes. The score is arithmetic over config/leads.yaml,
so it is the same every time and every point shows where it came from. The model
infers likely pain points and writes the message; it never touches the score.

    python -m aeo.leads           # the fictional samples, end to end
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml

from . import db, enrich as _enrich, pricing
from .config import ROOT, env, short_hash
from .cost import Budget, BudgetExhausted

LEADS_CONFIG = ROOT / "config" / "leads.yaml"
NEEDS_REVIEW = "needs_review"


@dataclass
class FitDefinition:
    raw: dict

    @property
    def icp(self) -> dict:
        return self.raw["icp"]

    @property
    def disq(self) -> dict:
        return self.raw["disqualifiers"]

    @property
    def routing(self) -> list[dict]:
        return self.raw["routing"]

    @property
    def drafting(self) -> dict:
        return self.raw.get("drafting", {})

    @property
    def samples(self) -> list[dict]:
        return self.raw.get("samples", [])

    @property
    def seller(self) -> dict:
        return self.raw.get("seller", {})

    def budget(self) -> Budget:
        caps = self.raw.get("enrichment", {}).get("caps") or {}
        return Budget(apify_calls=int(caps.get("apify_calls", 12)),
                      serper_calls=int(caps.get("serper_calls", 14)),
                      apify_usd_per_call=Decimal(str(caps.get("apify_usd_per_call", "0.10"))))

    @property
    def max_points(self) -> dict:
        """The top of the range, derived from the same weights the scorer reads."""
        icp = self.icp
        top = lambda rows: max((int(r.get("points", 0)) for r in rows), default=0)  # noqa: E731
        parts = {"headcount": top(icp["headcount"]["bands"]),
                 "growth": top((icp.get("headcount_growth") or {}).get("bands") or []),
                 "seniority": top(icp["seniority"]), "function": top(icp["function"]),
                 "industry": top(icp["industry"])}
        fit = sum(parts.values())
        intent = sum(int(r.get("points", 0)) for r in icp["intent"])   # signals stack
        return {**parts, "fit": fit, "intent": intent, "total": fit + intent}

    @property
    def fit_hash(self) -> str:
        return short_hash({"icp": self.icp, "disq": self.disq, "routing": self.routing})

    def method(self) -> dict:
        """The policy as the UI renders it, read from the config so the two cannot drift."""
        return {"icp": self.icp, "disqualifiers": self.disq, "routing": self.routing,
                "enrichment": self.raw.get("enrichment", {}), "seller": self.seller,
                "max_points": self.max_points, "fit_hash": self.fit_hash}


def load_fit(path: Path | None = None) -> FitDefinition:
    return FitDefinition(yaml.safe_load((path or LEADS_CONFIG).read_text(encoding="utf-8")))


def _match(text: str, terms: list[str]) -> bool:
    """Word-boundary match. A substring test disqualified "no INTERNal training" on "intern"."""
    t = (text or "").lower()
    for term in (x.lower().strip() for x in terms):
        if term:
            left = r"\b" if term[:1].isalnum() else ""
            right = r"\b" if term[-1:].isalnum() else ""
            if re.search(f"{left}{re.escape(term)}{right}", t):
                return True
    return False


def _first_rule(text: str, rules: list[dict]) -> dict | None:
    return next((r for r in rules if _match(text, r["match"])), None)


def growth(conn, domain: str, headcount: int | None, name: str | None, fit: FitDefinition) -> dict:
    """Record today's headcount; report growth only against a reading at least min_days old."""
    cfg = fit.icp.get("headcount_growth") or {}
    min_days = int(cfg.get("min_days", 7))
    prior = db.prior_snapshot(conn, domain, min_days) if domain else None
    if headcount is not None and domain:
        db.record_snapshot(conn, domain=domain, headcount=headcount, company_name=name)

    if not prior or headcount is None or not prior.get("headcount"):
        return {"known": False, "detail": f"first sighting; growth needs a second reading at "
                                          f"least {min_days} days later"}
    before = int(prior["headcount"])
    pct = round(100.0 * (headcount - before) / before, 1)
    detail = f"{before:,} to {headcount:,} since {prior['observed_at'][:10]}"
    band = next((b for b in cfg.get("bands", []) if pct >= float(b["min_pct"])),
                {"label": "shrinking", "points": 0})
    return {"known": True, "pct": pct, "label": band["label"], "points": int(band["points"]),
            "detail": detail}


def free_mail_reason(domain: str, fit: FitDefinition) -> str | None:
    if domain in {x.lower() for x in fit.disq.get("free_email_domains", [])} | _enrich.FREE_MAIL:
        return f"personal email domain ({domain}), no company behind it"
    return None


def disqualify(lead: dict, enriched: dict, fit: FitDefinition) -> str | None:
    d = fit.disq
    reason = free_mail_reason(enriched.get("domain", ""), fit)
    if reason:
        return reason
    # The self-written LinkedIn headline is left out on purpose: "student of the craft" is flattery.
    blob = " ".join(str(x or "") for x in (lead.get("note"), enriched.get("title")))
    role = next((r for r in d.get("blocked_roles", []) if _match(blob, [r])), None)
    if role:
        return f"role signal '{role}', not a buyer"
    ind = enriched.get("industry") or ""
    if any(b and _match(ind, [b]) for b in d.get("blocked_industries", [])):
        return f"industry '{ind}' is excluded"
    hc = enriched.get("headcount")
    if hc is not None and hc < int(d.get("min_headcount", 0)):
        return f"{hc} employees, below the {d['min_headcount']} floor"
    return None


def score(lead: dict, enriched: dict, fit: FitDefinition,
          growth_info: dict | None = None) -> tuple[int, list[dict], list[dict]]:
    """Returns (total, breakdown, gaps). A factor we could not measure goes in gaps, never as +0."""
    icp, rows, gaps = fit.icp, [], []

    def add(factor: str, detail: str, points: int) -> None:
        rows.append({"factor": factor, "detail": detail, "points": int(points)})

    def gap(factor: str, why: str) -> None:
        gaps.append({"factor": factor, "why": why})

    hc = enriched.get("headcount")
    band = next((b for b in icp["headcount"]["bands"] if hc is not None and b["min"] <= hc <= b["max"]), None)
    if hc is None:
        gap("Headcount", "no company record")
    elif band:
        add("Headcount", f"{hc:,} employees", band["points"])
    else:
        gap("Headcount", f"{hc:,} employees falls outside every band")

    g = growth_info or {}
    if g.get("known"):
        add("Headcount growth", f"{g['pct']:+.1f}%, {g['label']} ({g['detail']})", g["points"])
    else:
        gap("Headcount growth", g.get("detail") or "needs a second sighting")

    title = enriched.get("title") or ""
    sen = _first_rule(title, icp["seniority"]) if title else None
    if sen:
        add("Seniority", f"{title} ({sen['label']})", sen["points"])
    else:
        gap("Seniority", f"'{title}' matches no seniority rule" if title else "no job title found")

    fn = _first_rule(f"{title} {enriched.get('headline') or ''}", icp["function"])
    if fn:
        add("Function", fn["label"], fn["points"])
    else:
        gap("Function", "the title maps to no target function")

    ind = enriched.get("industry") or ""
    ind_rule = _first_rule(ind, icp["industry"]) if ind else None
    if ind_rule:
        add("Industry", ind, ind_rule["points"])
    else:
        gap("Industry", f"'{ind}' is outside the target industries" if ind else "no industry on the company page")

    by_signal = {r["signal"]: r for r in icp["intent"]}
    signals = [s for s in lead.get("signals") or [] if s in by_signal]
    if not signals:
        gap("Intent", "no first-party behaviour on this record, so it cannot clear the intent gate")
    for s in signals:
        add("Intent", by_signal[s].get("label", s), by_signal[s]["points"])

    for f in fit.raw.get("never_guessed", []):
        gap(f.replace("_", " ").capitalize(), "not obtainable for a private company, never estimated")
    return sum(r["points"] for r in rows), rows, gaps


def intent_points(breakdown: list[dict]) -> int:
    return sum(r["points"] for r in breakdown if r["factor"] == "Intent")


def route(total: int, breakdown: list[dict], fit: FitDefinition) -> dict:
    """Highest rule whose score floor and, where set, intent floor both clear."""
    intent = intent_points(breakdown)
    for rule in sorted(fit.routing, key=lambda r: -r["min_score"]):
        if total >= rule["min_score"] and intent >= (rule.get("min_intent") or 0):
            return rule
    return fit.routing[-1]


_SCHEMA = {
    "type": "object",
    "properties": {
        # No maxItems: the structured-output schema rejects it, so the cap is in the prompt.
        "pain_points": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "pain": {"type": "string", "description": "A problem this company probably has that the offer addresses."},
                "evidence": {"type": "string", "description": "The fact in the record that supports it."},
                "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
            },
            "required": ["pain", "evidence", "confidence"], "additionalProperties": False}},
        "subject": {"type": "string"},
        "message": {"type": "string"},
        "facts_used": {"type": "array", "items": {"type": "string"},
                       "description": "Each specific fact from the record the message leans on."},
    },
    "required": ["pain_points", "subject", "message", "facts_used"],
    "additionalProperties": False,
}

_PROMPT = """You are writing the first message to an inbound lead for {seller}. {offer}

Lead record. Every field was submitted by the lead or read from public company pages:
{record}

FIRST, infer up to {max_pain} pain points: problems this organisation probably has \
that the offer addresses, and how this person's role would feel them. Reason from \
size, industry, what the company says it does, and the contact's seniority and function.
- Name the record field each pain point rests on, in `evidence`.
- Mark `confidence` honestly. An empty list beats an invented one.

SECOND, write the first email, built on the strongest pain point.
- Open on something specific to this record, such as what the lead just did.
- No "I hope this finds you well" or "I wanted to reach out". If a sentence would \
survive swapping in another company's name, delete it.
- Under 110 words, ending on one question answerable in a sentence.
- Use only facts in the record. Revenue, valuation and funding are deliberately \
absent; do not mention, estimate or imply them.
- Present an inference as an inference ("I'd guess").
- Plain punctuation: no em dashes, no arrows.
- List in facts_used every specific fact the message leans on."""


def draft(lead: dict, enriched: dict, breakdown: list[dict], routing: dict,
          fit: FitDefinition, gaps: list[dict]) -> dict:
    key = env("ANTHROPIC_API_KEY")
    if not key:
        return {"error": "declared seam: no ANTHROPIC_API_KEY, so no draft. "
                         "Enrichment, scoring and routing all ran."}
    import anthropic

    record = {
        "name": f"{lead.get('first_name', '')} {lead.get('last_name', '')}".strip(),
        "company": enriched.get("company"), "title": enriched.get("title"),
        "linkedin_headline": enriched.get("headline"), "tenure_in_role": enriched.get("tenure"),
        "industry": enriched.get("industry"), "headcount": enriched.get("headcount"),
        "headquarters": enriched.get("hq"),
        "company_describes_itself_as": enriched.get("company_description"),
        "how_they_arrived": lead.get("source"), "behaviour": lead.get("signals"),
        "form_notes": lead.get("note"),
        "why_they_scored": [f"{r['factor']}: {r['detail']}" for r in breakdown],
        # Told what is missing, the model has no reason to fill it in.
        "what_we_do_not_know": [f"{g['factor']}: {g['why']}" for g in gaps],
        "routed_to": routing["route"],
    }
    try:
        resp = anthropic.Anthropic(api_key=key).messages.create(
            model=fit.drafting.get("model", "claude-opus-5"),
            max_tokens=int(fit.drafting.get("max_tokens", 2400)),
            output_config={"format": {"type": "json_schema", "schema": _SCHEMA}},
            messages=[{"role": "user", "content": _PROMPT.format(
                seller=fit.seller.get("name", "the seller"), offer=fit.seller.get("offer", "").strip(),
                record=json.dumps(record, indent=2, ensure_ascii=False),
                max_pain=int(fit.drafting.get("max_pain_points", 3)))}])
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}

    cost = pricing.cost_usd(pricing.usage_of(resp))
    if resp.stop_reason == "refusal":
        return {"error": "refused by safety classifier", "cost_usd": cost}
    if resp.stop_reason == "max_tokens":   # truncated JSON would otherwise read as a schema bug
        return {"error": "draft hit max_tokens; raise drafting.max_tokens", "cost_usd": cost}
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        out = json.loads(text)
    except json.JSONDecodeError:
        return {"error": "draft was not valid JSON", "cost_usd": cost}
    out["pain_points"] = out.get("pain_points", [])[:int(fit.drafting.get("max_pain_points", 3))]
    return {**out, "cost_usd": cost}


def flatten(rec: dict) -> dict:
    p, c = rec.get("person") or {}, rec.get("company") or {}
    return {
        "domain": rec.get("domain"), "company": c.get("name") or "",
        "industry": c.get("industry"), "headcount": c.get("headcount"),
        "title": p.get("title"), "headline": p.get("headline"), "tenure": p.get("tenure"),
        "hq": c.get("hq"), "company_description": c.get("description"),
        "linkedin_url": p.get("linkedin_url"),
    }


def process(lead: dict, fit: FitDefinition, budget: Budget, conn, on_note=None) -> dict:
    """One lead: disqualify, reconcile, score, route, draft. The order is the design:
    a record that may belong to another person must never reach the scorer."""
    rec = _enrich.enrich(lead, budget, on_note=on_note)
    e = flatten(rec)
    sen = _first_rule(e["title"] or "", fit.icp["seniority"]) if e["title"] else None
    fn = _first_rule(f"{e['title'] or ''} {e['headline'] or ''}", fit.icp["function"])
    base = {
        "email": lead["email"], "source": lead.get("source"),
        "name": f"{lead.get('first_name', '')} {lead.get('last_name', '')}".strip(),
        "company": e["company"], "domain": e["domain"], "enriched": int(rec["enriched"]),
        "industry": e["industry"], "headcount": e["headcount"], "title": e["title"],
        "seniority": sen and sen["label"], "job_function": fn and fn["label"],
        "linkedin_url": e["linkedin_url"], "reconciliation": rec["reconciliation"],
        "unknowns": rec["unknowns"], "trace": rec["trace"],
    }

    def stop(route_name: str, why: str, sla: int | None = None, dq: str | None = None) -> dict:
        return {**base, "route": route_name, "route_why": why, "sla_minutes": sla, "disqualified": dq}

    reason = free_mail_reason(e["domain"] or "", fit)   # about the address alone, so no record is involved
    if reason:
        return stop("disqualified", "Disqualifiers run before scoring and are absolute.", dq=reason)

    verdict = (rec["reconciliation"] or {}).get("verdict")
    if verdict == "mismatch":
        return stop(NEEDS_REVIEW, "The profile found does not reconcile with the email: "
                    f"{rec['reconciliation']['on']}. Probably a different person, so it goes "
                    "to a human instead of the scorer.", sla=240)
    if rec.get("blocked"):
        return stop(NEEDS_REVIEW, f"Declared seam: {rec['blocked']}. That is about our tooling, "
                    "not the lead, so a human looks and it is re-run later.", sla=240)
    if not rec["enriched"]:
        return stop(NEEDS_REVIEW, "Enrichment found nothing that reconciles. Scoring it would "
                    "invent a low number from missing data, so it goes to a human.", sla=240)

    # Only a reconciled record gets this far, so a stranger's profile cannot disqualify the lead.
    reason = disqualify(lead, e, fit)
    if reason:
        return stop("disqualified", "Disqualifiers run before scoring and are absolute.", dq=reason)

    g = growth(conn, e["domain"] or "", e["headcount"], e["company"], fit)
    total, breakdown, gaps = score(lead, e, fit, g)
    routing = route(total, breakdown, fit)
    if on_note:
        on_note(f"routed {routing['route']}, drafting")
    d = draft(lead, e, breakdown, routing, fit, gaps)
    return {**base, "score": total, "breakdown": breakdown, "gaps": gaps,
            "route": routing["route"], "sla_minutes": routing.get("sla_minutes"),
            "route_why": routing.get("why"),
            "headcount_growth": f"{g['pct']:+.1f}% ({g['label']})" if g.get("known") else None,
            "message": None if d.get("error") else f"{d.get('subject', '')}\n\n{d.get('message', '')}".strip(),
            "evidence": d.get("facts_used", []), "pain_points": d.get("pain_points", []),
            "error": d.get("error"), "cost_usd": d.get("cost_usd")}


def collect(fit: FitDefinition | None = None, on_progress=None, samples: list[dict] | None = None,
            run_id: int | None = None, on_note=None) -> int:
    """Process leads and store them. `run_id` appends to an existing run (the lookup form
    uses it, so one lookup does not replace the batch on screen)."""
    fit = fit or load_fit()
    say = on_progress or (lambda ev: None)
    rows = samples if samples is not None else fit.samples
    budget = fit.budget()

    with db.session() as conn:
        run_id = run_id or db.start_lead_run(conn, fit_hash=fit.fit_hash)
        say({"event": "run_started", "run_id": run_id, "steps": len(rows)})
        for i, lead in enumerate(rows, 1):
            try:
                row = process(lead, fit, budget, conn, on_note=on_note)
            except BudgetExhausted as exc:
                row = {"email": lead["email"], "route": "capped", "error": str(exc),
                       "name": f"{lead.get('first_name', '')} {lead.get('last_name', '')}".strip(),
                       "route_why": "The run hit its spend cap before this lead. Not a verdict "
                                    "on the lead; raise the cap in config/leads.yaml and re-run."}
            db.record_lead(conn, run_id, row)
            conn.commit()
            say({"event": "result", "step": i, "steps": len(rows), "email": lead["email"],
                 "route": row["route"], "score": row.get("score"), "drafted": bool(row.get("message"))})
        db.finish_lead_run(conn, run_id, notes=json.dumps(budget.summary()))

    say({"event": "run_finished", "run_id": run_id, "budget": budget.summary()})
    return run_id


def summarise(rows: list[dict]) -> dict:
    routes = Counter(r["route"] for r in rows)
    scored = [r["score"] for r in rows if r.get("score") is not None]
    drafted = [r for r in rows if r.get("message")]
    return {
        "total": len(rows), "routes": dict(routes), "scored": len(scored),
        "avg_score": round(sum(scored) / len(scored), 1) if scored else 0,
        "disqualified": routes.get("disqualified", 0), "needs_review": routes.get(NEEDS_REVIEW, 0),
        "drafted": len(drafted),
        "generic_drafts": sum(1 for r in drafted if not r.get("evidence")),   # a mail-merge cites nothing
        "cost_usd": round(sum(r.get("cost_usd") or 0 for r in rows), 4),
    }


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Run the sample leads end to end.")
    ap.add_argument("--limit", type=int, help="only the first N samples")
    args = ap.parse_args()

    fit = load_fit()

    def echo(ev: dict) -> None:
        if ev["event"] == "result":
            print(f"  [{ev['step']:>2}/{ev['steps']}] {ev['email']:<46} {str(ev['score']):>5} pts  "
                  f"{ev['route']:<13}{'drafted' if ev['drafted'] else ''}", flush=True)

    run_id = collect(fit=fit, on_progress=echo, samples=fit.samples[:args.limit or None])
    with db.session() as conn:
        s = summarise(db.leads(conn, run_id))
    print(f"\ndone. lead_run={run_id}  fit_hash={fit.fit_hash}  routes={s['routes']}  "
          f"anthropic ${s['cost_usd']:.4f}  generic drafts={s['generic_drafts']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
