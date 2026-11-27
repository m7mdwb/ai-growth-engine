"""Build the dashboard payload, and export it as one standalone HTML file.

The web app serves the same payload from /api, so the export is the same page with
the data baked in. The export redacts personal fields by default.

    python -m aeo.report                         # -> out/report.html
    python -m aeo.report --db data/demo.db --out docs/report.html
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

from . import analyze, config, db
from .config import ROOT
from .engines import ENGINE_LABELS

TEMPLATE = ROOT / "web" / "static" / "index.html"


def build_report(conn, cfg: config.Config, run_id: int | None = None) -> dict:
    rid = run_id or db.latest_run_id(conn)
    run = next((r for r in db.runs(conn) if r["id"] == rid), None)
    if run is None:
        return {"empty": True}
    obs, cits, comps = (db.rows_for_run(conn, t, rid) for t in ("observations", "citations", "competitors"))
    b_obs, b_cits = analyze.benchmark_only(cfg, obs), analyze.benchmark_only(cfg, cits)
    summary = analyze.summarise(b_obs, b_cits, analyze.benchmark_only(cfg, comps))
    bench = analyze.benchmark(obs, cfg)

    # One cell per query and engine, holding every repeat so disagreement stays visible.
    cells: dict[tuple, dict] = defaultdict(lambda: {"statuses": [], "live": True, "note": None})
    for o in obs:
        c = cells[(o["query_id"], o["engine"])]
        c["statuses"].append(o["status"])
        c["live"] = c["live"] and bool(o["is_live"])
        if not o["is_live"]:
            c["note"] = c["note"] or o.get("answer_excerpt")
        c["error"] = o.get("error")

    return {
        "empty": False, "run": run, "brand": cfg.brand_name,
        "summary": summary, "benchmark": bench,
        "score": analyze.score(bench, summary, obs, cfg),
        "source_gap": analyze.source_gap(obs, cits, cfg),
        "seo": analyze.seo_overlap(b_obs, b_cits),
        "cost": db.run_cost(conn, rid),
        "recommendations": db.recommendations(conn, rid),
        "grid": [{"query_id": q, "engine": e, **c, "stable": len(set(c["statuses"])) == 1}
                 for (q, e), c in cells.items()],
        "queries": [{"id": q.id, "text": q.text, "intent": q.intent, "benchmark": q.benchmark}
                    for q in cfg.queries],
        "engines": [{"key": k, "label": v} for k, v in ENGINE_LABELS.items() if cfg.engine_enabled(k)],
        "ambiguous": cfg.ambiguous,
        "stale_contract": run.get("query_set_hash") != cfg.query_set_hash,
    }


def trend(conn, cfg: config.Config) -> list[dict]:
    points = []
    for r in db.runs(conn):
        rows = [analyze.benchmark_only(cfg, db.rows_for_run(conn, t, r["id"]))
                for t in ("observations", "citations", "competitors")]
        s = analyze.summarise(*rows)
        points.append({"run_id": r["id"], "at": r["started_at"],
                       "comparable": r.get("query_set_hash") == cfg.query_set_hash,
                       "presence_rate": s["presence_rate"], "citation_share": s["citation_share"]})
    return points


def leads_payload(conn, redact: bool = False) -> dict:
    from . import leads as L
    fit = L.load_fit()
    rid = db.latest_lead_run_id(conn)
    if rid is None:
        return {"empty": True}
    run, rows = db.lead_run(conn, rid), db.leads(conn, rid)
    for r in rows:
        r["intent"] = L.intent_points(r["breakdown"])
    summary = L.summarise(rows)
    return {"empty": False, "run": run, "summary": summary, "routing": fit.routing,
            "method": fit.method(), "redacted": redact,
            "leads": [_redact(r) for r in rows] if redact else rows,
            "stale_fit": bool(run.get("fit_hash")) and run["fit_hash"] != fit.fit_hash}


def _scrub(text: str, tokens: list[str]) -> str:
    """Remove name parts from model-written text, which names the person freely."""
    for t in tokens:
        text = re.sub(rf"\b{re.escape(t)}\b", "[name]", text or "", flags=re.IGNORECASE)
    return text


# Fields of a lead row that may appear in a redacted export. Anything not listed is dropped,
# so a column added later stays out until someone decides it may be shown.
_SHOW = ("source", "company", "domain", "enriched", "industry", "headcount", "title", "seniority",
         "job_function", "score", "breakdown", "route", "sla_minutes", "headcount_growth",
         "unknowns", "gaps", "intent", "cost_usd")
_REVIEW_ROUTES = ("needs_review", "capped")


def _redact(row: dict) -> dict:
    email = row.get("email") or ""
    local, _, domain = email.partition("@")
    # The mailbox is often the name in another shape (maya.lindqvist@).
    tokens = [t for t in re.split(r"[\s._-]+", f"{row.get('name') or ''} {local}") if len(t) >= 3]
    recon = row.get("reconciliation") or {}
    # A mismatch names the stranger whose profile was found, in `detail` and in text built from it.
    # Review rows can also carry scraper or budget error text, so they get a fixed line.
    kept_why = row.get("route") not in _REVIEW_ROUTES or (
        recon.get("verdict") == "mismatch" and "Probably a different person" in (row.get("route_why") or ""))
    out = {k: row.get(k) for k in _SHOW if k in row}
    return {
        **out, "name": "[redacted]", "email": f"***@{domain}" if domain else "[redacted]",
        "linkedin_url": None, "trace": [],
        "pain_points": [{**p, "pain": _scrub(p.get("pain", ""), tokens),
                         "evidence": _scrub(p.get("evidence", ""), tokens)}
                        for p in row.get("pain_points") or []],
        "evidence": [_scrub(e, tokens) for e in row.get("evidence") or []],
        "route_why": _scrub(row.get("route_why") or "", tokens) if kept_why
                     else "Sent to a person for review. The lookup detail is not shown in this export.",
        "disqualified": _scrub(row.get("disqualified") or "", tokens) or None,
        "reconciliation": {"verdict": recon.get("verdict"), "on": _scrub(recon.get("on", ""), tokens),
                           "detail": "" if recon.get("verdict") == "mismatch"
                           else _scrub(recon.get("detail", ""), tokens)},
        "error": "An error was recorded for this lead. Its text is not shown in this export."
                 if row.get("error") else None,
        "message": (f"Draft redacted in this export. It cited {len(row.get('evidence') or [])} "
                    "facts from the record." if row.get("message") else None),
    }


def export(out: Path, *, include_personal: bool = False, with_recommendations: bool = False,
           db_path: Path | None = None) -> Path:
    cfg = config.load()
    with db.session(db_path) as conn:
        report = build_report(conn, cfg)
        if with_recommendations and not report.get("empty") and not report["recommendations"]:
            from . import recommend
            rid = report["run"]["id"]
            recs = recommend.build(report["benchmark"], report["source_gap"], report["seo"],
                                   report["summary"], cfg, db.rows_for_run(conn, "citations", rid))
            if not recs.get("error"):
                db.save_recommendations(conn, rid, recs)
            report["recommendations"] = recs
        payload = {"report": report, "trend": trend(conn, cfg),
                   "leads": leads_payload(conn, redact=not include_personal)}

    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")   # keep </script> inert
    html = TEMPLATE.read_text(encoding="utf-8").replace(
        "<!--EMBED-->", f"<script>window.__AEO_DATA__ = {blob};</script>")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8", newline="\n")
    return out


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Write the standalone HTML report.")
    ap.add_argument("--out", type=Path, default=ROOT / "out" / "report.html")
    ap.add_argument("--db", type=Path, help="database to read (default: the working database)")
    ap.add_argument("--with-recommendations", action="store_true",
                    help="generate and store recommendations if the run has none (one model call)")
    ap.add_argument("--include-personal", action="store_true",
                    help="embed lead names, emails, profile URLs and drafts; off by default")
    a = ap.parse_args()
    p = export(a.out, include_personal=a.include_personal,
               with_recommendations=a.with_recommendations, db_path=a.db)
    print(f"{p}\n{'personal fields embedded, do not share' if a.include_personal else 'personal fields redacted'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
