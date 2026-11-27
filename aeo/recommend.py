"""Write 3 to 5 recommendations from the measured evidence, then check them.

The model sees only computed tables: the benchmark, the source gap and the SEO
overlap. It never sees raw answers, and every domain it quotes as evidence is
checked against the citations the run collected.
"""

from __future__ import annotations

import json
import re

from .config import Config, env

_SCHEMA = {
    "type": "object",
    "properties": {
        "recommendations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "The action, imperative, 6 to 10 words."},
                    "why": {"type": "string", "description": "The reasoning, quoting the numbers given."},
                    "evidence": {"type": "array", "items": {"type": "string"},
                                 "description": "The exact data points above that this rests on."},
                    "effort": {"type": "string", "enum": ["low", "medium", "high"]},
                    "horizon": {"type": "string", "enum": ["weeks", "months", "quarters"]},
                    "measure_with": {"type": "string",
                                     "description": "Which number on this dashboard would move."},
                },
                "required": ["title", "why", "evidence", "effort", "horizon", "measure_with"],
                "additionalProperties": False,
            },
        },
        "seo_verdict": {"type": "string",
                        "description": "Does SEO feed AI answers here, on this evidence? Say if it is too thin."},
    },
    "required": ["recommendations", "seo_verdict"],
    "additionalProperties": False,
}

_PROMPT = """You are advising {brand} on how it appears inside AI assistants and \
generative search. {description}

Everything below was measured by the tool.

## The benchmark
{brand} appears in {appear_in} of {out_of} buyer-intent queries. Of those, {cited} \
carried a link to its own site and {mentioned} named it without a link.

## The queries it lost
{lost}

## What the answers on those queries cite instead, by kind of source
{kinds}

## Per-query detail on the lost queries
{per_query}

## Do Google AI Overviews cite what ranks organically?
{seo}

## What was not measured
{gaps}

---

Write 3 to 5 recommendations.
- Each one rests on a number above, quoted in `evidence`. No data, no recommendation.
- Name the specific sites and source types that appear. "Get reviewed on the sites \
cited for query X" is a recommendation; "build topical authority" is not.
- If the winning citations are third-party roundups, review sites or competitor pages, \
say so plainly: the work is earning placements there, not editing {brand}'s own site.
- Treat cited and mentioned separately where it matters.
- `measure_with` names a number this dashboard reports: the N-of-{out_of} count, \
citation share, the competitor list or the cited-domain ranking.
- For `seo_verdict`, use only the overlap figure. If the sample is too small, say so.
- Recommend nothing whose effect a re-run of this tool could not show.
- Plain punctuation: no em dashes."""


def _fmt_kinds(gap: dict) -> str:
    lines = []
    for k in gap["kinds"]:
        top = ", ".join("%s (%d)" % (d["domain"], d["n"]) for d in k["top_domains"])
        where = "The brand appears here." if k["we_appear"] else "The brand does not appear here."
        lines.append(f"- {k['label']}: {k['citations']} citations. {where} Top: {top}")
    return "\n".join(lines) or "(no citations recorded on the lost queries)"


def _fmt_per_query(gap: dict) -> str:
    lines = ['- "%s" cites: %s' % (q["query"], ", ".join(d["domain"] for d in q["domains"][:6]))
             for q in gap["per_query"][:12]]
    return "\n".join(lines) or "(none)"


# Multi-label on purpose: a single label plus TLD would find "blog.app" inside "blog.app.example.com".
_DOMAIN_RE = re.compile(
    r"(?<![\w.])((?:[a-z0-9][a-z0-9-]{0,62}\.)+(?:com|org|net|io|ai|app|co|edu|dev|us|uk|"
    r"de|fr|nl|eu|es|it|se|ch|at|be|pl|cz|ie|no|dk|fi|ee|info|news|blog|tech|money|finance))\b",
    re.IGNORECASE)


def check_evidence(out: dict, cfg: Config, citations: list[dict]) -> dict:
    """Every domain in an `evidence` entry must be one the run actually cited.

    Only `evidence` is checked: a title or reason may rightly name a site the brand is not on yet.
    """
    known = set(cfg.owned_domains) | {(c.get("domain") or "").lower() for c in citations}
    known.discard("")
    checked, unsupported = 0, []
    for i, r in enumerate(out.get("recommendations") or [], 1):
        for ev in r.get("evidence") or []:
            for dom in _DOMAIN_RE.findall(ev or ""):
                checked += 1
                d = dom.lower()
                if not any(d == k or d.endswith("." + k) or k.endswith("." + d) for k in known):
                    unsupported.append({"n": i, "title": r.get("title", ""), "domain": dom})
    return {"domains_checked": checked, "unsupported": unsupported, "known_domains": len(known)}


def build(bench: dict, gap: dict, seo: dict, summary: dict, cfg: Config,
          citations: list[dict]) -> dict:
    """Returns {recommendations, seo_verdict, evidence_check, error}. A failure is a marked seam."""
    key = env("ANTHROPIC_API_KEY")
    if not key:
        return {"recommendations": [], "seo_verdict": None,
                "error": "declared seam: no ANTHROPIC_API_KEY. The measured panels above are "
                         "unaffected; only the written recommendations are missing."}

    import anthropic

    engines = ", ".join(sorted(summary["by_engine"])) or "none"
    gaps = [f"Only these engines returned answers: {engines}. The count covers those engines only."]
    if bench["unmeasured"]:
        gaps.append(f"{len(bench['unmeasured'])} queries had no live reading and are left "
                    f"out of the count: {', '.join(bench['unmeasured'])}.")
    if seo["queries_compared"] < 3:
        gaps.append(f"The SEO overlap rests on {seo['queries_compared']} queries, too few for a verdict.")

    prompt = _PROMPT.format(
        brand=cfg.brand_name, description=cfg.brand.get("description", "").strip(),
        appear_in=bench["appear_in"], out_of=bench["out_of"],
        cited=bench["cited"], mentioned=bench["mentioned"],
        lost="\n".join(f'- "{r["query"]}" ({r["intent"]})' for r in bench["lost"])
             or "(none: the brand appears in every measured query)",
        kinds=_fmt_kinds(gap), per_query=_fmt_per_query(gap),
        seo=json.dumps(seo, indent=1), gaps="\n".join(f"- {g}" for g in gaps))

    rcfg = cfg.raw.get("recommendations", {})
    try:
        resp = anthropic.Anthropic(api_key=key).messages.create(
            model=rcfg.get("model", "claude-opus-5"),
            max_tokens=int(rcfg.get("max_tokens", 8000)),
            output_config={"format": {"type": "json_schema", "schema": _SCHEMA}},
            messages=[{"role": "user", "content": prompt}])
    except Exception as exc:  # noqa: BLE001
        return {"recommendations": [], "seo_verdict": None, "error": f"{type(exc).__name__}: {exc}"}

    if resp.stop_reason == "max_tokens":
        return {"recommendations": [], "seo_verdict": None,
                "error": "recommendations hit max_tokens; raise recommendations.max_tokens"}
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        out = json.loads(text)
    except json.JSONDecodeError:
        return {"recommendations": [], "seo_verdict": None, "error": "response was not valid JSON"}
    from . import pricing
    out.update(error=None, evidence_check=check_evidence(out, cfg, citations),
               cost_usd=pricing.cost_usd(pricing.usage_of(resp)))
    return out
