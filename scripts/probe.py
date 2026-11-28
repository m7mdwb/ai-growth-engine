"""One real call per integration, PASS or FAIL, with the shape of what came back.

Run this before trusting any adapter: a broken integration and a mocked one both
render a plausible dashboard. Each probe calls the shipping code path.

    python scripts/probe.py                    # the probes that need no subject
    python scripts/probe.py --only 1
    python scripts/probe.py --profile-url URL --company-url URL --name "First Last" --company Acme
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _s in (sys.stdout, sys.stderr):
    _s.reconfigure(encoding="utf-8", errors="replace")   # Windows consoles choke on scraped emoji

from aeo import config, enrich, engines, leads, search  # noqa: E402
from aeo.cost import Budget  # noqa: E402


def p_claude(a):
    """Does the Claude answer carry parseable citations? Without them nothing can be 'cited'."""
    if not os.getenv("ANTHROPIC_API_KEY"):
        return None, "no ANTHROPIC_API_KEY", {}
    r = engines.claude(config.load().queries[0].text, config.load())
    ok = bool(r.answer) and any(c["domain"] for c in r.citations)
    return ok, r.error or f"{len(r.answer)} chars, {len(r.citations)} citations", \
        {"domains": sorted({c["domain"] for c in r.citations})[:10], "usage": r.usage}


def p_aio(a):
    """Does the AI Overviews scrape return an overview, and what does it cost?"""
    if not os.getenv("APIFY_TOKEN"):
        return None, "no APIFY_TOKEN", {}
    r = engines.ai_overviews(config.load().queries[0].text, config.load())
    return bool(r.answer) and not r.error, r.error or r.note or f"{len(r.answer)} chars", \
        {"sources": len(r.citations), "serp": len(r.serp), "cost_usd": r.cost_usd}


def p_app(engine):
    """Does the engine return an answer with sources, and what does one answer cost?"""
    def probe(a):
        cfg = config.load()
        r = engines.ENGINES[engine](cfg.queries[0].text, cfg)
        if not r.is_live:
            return None, r.note, {}
        return bool(r.answer) and not r.error, r.error or f"{len(r.answer)} chars, {len(r.citations)} citations",             {"domains": sorted({c["domain"] for c in r.citations})[:10], "cost_usd": r.cost_usd}
    return probe


def p_serper(a):
    if not os.getenv("SERPER_API_KEY"):
        return None, "no SERPER_API_KEY", {}
    if not (a.name and a.company):
        return None, "pass --name and --company", {}
    hits = search.search(f'site:linkedin.com/in "{a.name}" "{a.company}"', count=5)
    prof = [h["url"] for h in hits if "linkedin.com/in/" in h["url"]]
    return bool(prof), f"{len(hits)} results, {len(prof)} profile URLs", {"top": prof[:3]}


def p_person(a):
    if not os.getenv("APIFY_TOKEN"):
        return None, "no APIFY_TOKEN", {}
    if not a.profile_url:
        return None, "pass --profile-url", {}
    b = Budget(apify_calls=2)
    rec = enrich.scrape_person(a.profile_url, b)
    return bool(rec.get("title")), f"title={'yes' if rec.get('title') else 'NO'}", \
        {"keys": sorted(rec), "actor": rec.get("source_actor"), "cost_usd": b.apify_usd}


def p_company(a):
    if not os.getenv("APIFY_TOKEN"):
        return None, "no APIFY_TOKEN", {}
    if not a.company_url:
        return None, "pass --company-url", {}
    b = Budget(apify_calls=1)
    rec = enrich.scrape_company(a.company_url, b)
    return rec.get("headcount") is not None, f"headcount={rec.get('headcount')}", \
        {"industry": rec.get("industry"), "website": rec.get("website"), "cost_usd": b.apify_usd}


def p_draft(a):
    """Does the draft come back in the schema, with facts_used filled in?"""
    if not os.getenv("ANTHROPIC_API_KEY"):
        return None, "no ANTHROPIC_API_KEY", {}
    fit = leads.load_fit()
    lead = fit.samples[0]
    e = {"company": "Northwind Analytics", "title": "Head of Revenue Operations",
         "industry": "Software Development", "headcount": 640}
    d = leads.draft(lead, e, [{"factor": "Headcount", "detail": "640 employees", "points": 20}],
                    {"route": "hot"}, fit, [])
    facts = d.get("facts_used") or []
    return bool(facts) and not d.get("error"), d.get("error") or f"{len(facts)} facts cited", \
        {"subject": d.get("subject"), "cost_usd": d.get("cost_usd")}


PROBES = [("Claude web search, parseable citations", p_claude),
          ("Google AI Overviews via Apify", p_aio),
          ("ChatGPT app via Apify", p_app("chatgpt")),
          ("Perplexity app via Apify", p_app("perplexity")),
          ("Gemini with Google Search grounding", p_app("gemini")),
          ("Serper, LinkedIn profile search", p_serper),
          ("Apify, LinkedIn person", p_person),
          ("Apify, LinkedIn company", p_company),
          ("Anthropic draft, JSON schema", p_draft)]


def main() -> int:
    ap = argparse.ArgumentParser(description="One call per integration.")
    ap.add_argument("--only", type=int, help="run one probe by number")
    ap.add_argument("--name"), ap.add_argument("--company")
    ap.add_argument("--profile-url"), ap.add_argument("--company-url")
    a = ap.parse_args()
    failed = 0
    for i, (name, fn) in enumerate(PROBES, 1):
        if a.only and i != a.only:
            continue
        try:
            ok, detail, ev = fn(a)
        except Exception as exc:  # noqa: BLE001 - one dead probe must not stop the rest
            ok, detail, ev = False, f"{type(exc).__name__}: {exc}", {}
        print(f"[{i}] {'SKIP' if ok is None else 'PASS' if ok else 'FAIL'}  {name}: {detail}")
        if ev:
            print("    " + json.dumps(ev, default=str)[:400])
        failed += ok is False
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
