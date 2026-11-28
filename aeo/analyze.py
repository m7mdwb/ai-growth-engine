"""Turn answers into observations, and observations into the numbers on the page.

All of it is lookups and arithmetic. No model decides whether the brand appeared,
what kind of source a domain is, or what the score is, so the same run always
reads the same way.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict

from .config import Config
from .engines import EngineResult

CITED = "cited"           # named, and the answer linked one of our domains
MENTIONED = "mentioned"   # named, no link
ABSENT = "absent"
UNMEASURED = "unmeasured" # a seam, an error or an empty answer; never counted as absent


def _pattern(term: str) -> re.Pattern:
    """Case-insensitive, word-bounded where the term starts or ends with a word character."""
    esc = re.escape(term.strip())
    left = r"\b" if term[:1].isalnum() else ""
    right = r"\b" if term[-1:].isalnum() else ""
    return re.compile(f"{left}{esc}{right}", re.IGNORECASE)


def _first_index(text: str, terms: list[str]) -> int | None:
    hits = [m.start() for t in terms if (m := _pattern(t).search(text))]
    return min(hits) if hits else None


def _ambiguous_hit(text: str, rule: dict) -> int | None:
    """A bare ambiguous term counts only with one of its context words within 300 characters."""
    for m in _pattern(rule["term"]).finditer(text):
        window = text[max(0, m.start() - 300): m.end() + 300].lower()
        if any(w.lower() in window for w in rule.get("requires_context", [])):
            return m.start()
    return None


def _is_owned(domain: str, owned: list[str]) -> bool:
    d = (domain or "").lower()
    return any(d == o or d.endswith("." + o) for o in owned)


def classify(result: EngineResult, cfg: Config) -> dict:
    """One answer becomes one observation plus its citations and competitors."""
    if not result.is_live or result.error or not (result.answer or "").strip():
        note = result.note
        if result.is_live and not result.error and not note:
            note = "engine returned an empty answer; recorded as unmeasured"
        return {"status": UNMEASURED, "brand_rank": None, "answer_chars": 0,
                "answer_excerpt": None, "citations": [], "competitors": [],
                "serp_domains": [], "error": result.error, "note": note}

    text = result.answer
    owned = cfg.owned_domains
    citations = [{**c, "is_owned": int(_is_owned(c.get("domain", ""), owned))}
                 for c in result.citations]

    # The earliest mention counts, whichever kind it is: an ambiguous term with context can come first.
    hits = [h for h in [_first_index(text, cfg.brand_aliases),
                        *(_ambiguous_hit(text, r) for r in cfg.ambiguous)] if h is not None]
    brand_at = min(hits) if hits else None

    if any(c["is_owned"] for c in citations):
        status = CITED
    elif brand_at is not None:
        status = MENTIONED
    else:
        status = ABSENT

    positions = {c["name"]: at for c in cfg.competitors
                 if (at := _first_index(text, c["aliases"])) is not None}
    ordered = sorted(positions.items(), key=lambda kv: kv[1])
    competitors = [{"name": n, "rank": i + 1} for i, (n, _) in enumerate(ordered)]
    brand_rank = None if brand_at is None else 1 + sum(1 for _, at in ordered if at < brand_at)

    return {
        "status": status, "brand_rank": brand_rank,
        "answer_chars": len(text), "answer_excerpt": text[:600],
        "citations": citations, "competitors": competitors,
        "serp_domains": [s["domain"] for s in result.serp if s.get("domain")],
        "error": result.error, "note": result.note,
    }


def _live(o: dict) -> bool:
    return bool(o.get("is_live")) and not o.get("error") and o["status"] != UNMEASURED


def benchmark_only(cfg: Config, rows: list[dict]) -> list[dict]:
    """Branded controls are asked and shown, but they would win their own name for free."""
    ids = cfg.benchmark_ids
    return [r for r in rows if r["query_id"] in ids]


def summarise(observations: list[dict], citations: list[dict], competitors: list[dict]) -> dict:
    """Rates over live readings only; a seam never sits in a denominator."""
    live = [o for o in observations if _live(o)]
    total = len(live)

    def rate(pred) -> float:
        return round(100 * sum(1 for o in live if pred(o)) / total, 1) if total else 0.0

    by_engine: dict[str, dict] = defaultdict(lambda: {"n": 0, "cited": 0, "mentioned": 0})
    for o in live:
        e = by_engine[o["engine"]]
        e["n"] += 1
        if o["status"] in (CITED, MENTIONED):
            e[o["status"]] += 1
    for e in by_engine.values():
        e["presence_rate"] = round(100 * (e["cited"] + e["mentioned"]) / e["n"], 1)

    owned_cites = sum(1 for c in citations if c.get("is_owned"))
    owned_domains = {c["domain"] for c in citations if c.get("is_owned")}
    domains = Counter(c["domain"] for c in citations if c.get("domain"))

    statuses: dict[str, list[str]] = defaultdict(list)
    for o in live:
        statuses[f"{o['query_id']}|{o['engine']}"].append(o["status"])
    repeated = [s for s in statuses.values() if len(s) > 1]
    unstable = sum(1 for s in repeated if len(set(s)) > 1)

    return {
        "observations": total,
        "presence_rate": rate(lambda o: o["status"] in (CITED, MENTIONED)),
        "cited_rate": rate(lambda o: o["status"] == CITED),
        "citation_share": round(100 * owned_cites / len(citations), 1) if citations else 0.0,
        "owned_citations": owned_cites,
        "total_citations": len(citations),
        "by_engine": dict(by_engine),
        "domains": [{"domain": d, "citations": n, "is_owned": int(d in owned_domains)}
                    for d, n in domains.most_common(20)],
        "competitors": [{"name": n, "appearances": c}
                        for n, c in Counter(c["name"] for c in competitors).most_common(15)],
        "variance": {"repeated_cells": len(repeated), "unstable_cells": unstable,
                     "unstable_pct": round(100 * unstable / len(repeated), 1) if repeated else 0.0},
    }


def benchmark(observations: list[dict], cfg: Config) -> dict:
    """"We appear in N of M": a count of benchmark queries won, never a percentage.

    A query is won if any engine cited or mentioned the brand on any repeat. Queries
    with no live reading are named as unmeasured and left out of the count.
    """
    by_q: dict[str, list[dict]] = defaultdict(list)
    for o in observations:
        by_q[o["query_id"]].append(o)

    rows = []
    for q in (q for q in cfg.queries if q.benchmark):
        live = [o for o in by_q.get(q.id, []) if _live(o)]
        statuses = {o["status"] for o in live}
        state = (UNMEASURED if not live else CITED if CITED in statuses
                 else MENTIONED if MENTIONED in statuses else ABSENT)
        rows.append({"query_id": q.id, "query": q.text, "intent": q.intent, "state": state,
                     "won": state in (CITED, MENTIONED),
                     "engines_measured": len({o["engine"] for o in live})})

    measured = [r for r in rows if r["state"] != UNMEASURED]
    return {
        "appear_in": sum(1 for r in measured if r["won"]),
        "out_of": len(rows),
        "measured": len(measured),
        "unmeasured": [r["query_id"] for r in rows if r["state"] == UNMEASURED],
        "cited": sum(1 for r in measured if r["state"] == CITED),
        "mentioned": sum(1 for r in measured if r["state"] == MENTIONED),
        "rows": rows,
        "lost": [r for r in measured if not r["won"]],
    }


# Default labels, written for the example brand; `domains.source_kind_labels` overrides them.
SOURCE_KINDS = {
    "owned": "Our own domains",
    "review_platform": "App stores, review and comparison sites",
    "competitor_owned": "A tracked competitor's own site",
    "vendor": "Other apps', banks' and vendors' own sites",
    "major_publisher": "Major press and finance media",
    "community": "Community and social",
    "editorial": "Blogs, roundups and other unclassified sites",
}


def classify_domain(domain: str, cfg: Config) -> str:
    d = (domain or "").lower()
    if _is_owned(d, cfg.owned_domains):
        return "owned"
    for kind, listed in cfg.source_kinds.items():
        if any(d == x or d.endswith("." + x) for x in listed):
            return kind
    # A competitor cited from its own site: first label vs the seed names and aliases, alphanumerics only.
    label = re.sub(r"[^a-z0-9]", "", d.split(".")[0])
    for c in cfg.competitors:
        for name in [c["name"], *c["aliases"]]:
            flat = re.sub(r"[^a-z0-9]", "", name.lower())
            if flat and label and (flat == label or (len(flat) > 5 and flat in label)):
                return "competitor_owned"
    return "editorial"


def source_gap(observations: list[dict], citations: list[dict], cfg: Config) -> dict:
    """On the benchmark queries we lost: which domains the answers cited, by kind of source."""
    lost_ids = {r["query_id"] for r in benchmark(observations, cfg)["lost"]}
    q_text = {q.id: q.text for q in cfg.queries}
    kinds: Counter = Counter()
    kind_domains: dict[str, Counter] = defaultdict(Counter)
    per_query: dict[str, Counter] = defaultdict(Counter)

    for c in citations:
        if c["query_id"] in lost_ids:
            kind = classify_domain(c.get("domain", ""), cfg)
            kinds[kind] += 1
            kind_domains[kind][c["domain"]] += 1
            per_query[c["query_id"]][c["domain"]] += 1

    labels = {**SOURCE_KINDS, **(cfg.raw.get("domains", {}).get("source_kind_labels") or {})}
    return {
        "lost_queries": len(lost_ids),
        "kinds": [{"kind": k, "label": labels.get(k, k), "citations": n,
                   "we_appear": k == "owned",
                   "top_domains": [{"domain": d, "n": c} for d, c in kind_domains[k].most_common(6)]}
                  for k, n in kinds.most_common()],
        "per_query": [{"query_id": qid, "query": q_text.get(qid, qid),
                       "domains": [{"domain": d, "n": n} for d, n in doms.most_common(8)]}
                      for qid, doms in per_query.items()],
    }


def score(bench: dict, summary: dict, observations: list[dict], cfg: Config) -> dict:
    """A 0-100 score built from four components that each keep their own points.

    A component that could not be measured is excluded from the denominator and
    named, never scored as zero.
    """
    floor = max(1, cfg.rank_floor)
    measured_q = bench["measured"]
    out: list[dict] = []

    def add(key: str, fraction: float | None, detail: str, why_not: str = "") -> None:
        c = cfg.score_components.get(key) or {}
        points = int(c.get("points", 0))
        out.append({"key": key, "label": c.get("label", key), "max": points,
                    "why": c.get("why", ""), "measured": fraction is not None,
                    "earned": 0.0 if fraction is None else round(points * fraction, 1),
                    "detail": why_not if fraction is None else detail})

    add("presence", bench["appear_in"] / measured_q if measured_q else None,
        f"{bench['appear_in']} of {measured_q} measured benchmark queries named the brand",
        "no benchmark query was measured on this run")
    add("citation_quality", bench["cited"] / measured_q if measured_q else None,
        f"{bench['cited']} of {measured_q} carried a link to the brand's site",
        "no benchmark query was measured on this run")
    total_c = summary["total_citations"]
    add("citation_share", summary["owned_citations"] / total_c if total_c else None,
        f"{summary['owned_citations']} of {total_c} cited sources are the brand's domains",
        "the answers cited nothing on this run")

    ranks = [o["brand_rank"] for o in observations
             if o.get("brand_rank") and _live(o) and o["query_id"] in cfg.benchmark_ids]
    if ranks:
        fracs = [max(0.0, (floor - (r - 1)) / floor) for r in ranks]
        add("answer_rank", sum(fracs) / len(fracs),
            f"named at position {sum(ranks) / len(ranks):.1f} on average across {len(ranks)} "
            f"answers; position {floor + 1} or lower scores nothing")
    else:
        add("answer_rank", None, "", "not named in any measured answer, so there is no position")

    earned = sum(c["earned"] for c in out)
    return {"earned": round(earned), "out_of": sum(c["max"] for c in out if c["measured"]),
            "max": sum(c["max"] for c in out), "hash": cfg.score_hash,
            "components": out, "excluded": [c for c in out if not c["measured"]]}


def seo_overlap(observations: list[dict], citations: list[dict]) -> dict:
    """Of the domains an AI Overview cited, how many also ranked organically for the same query."""
    serp: dict[str, set] = defaultdict(set)
    for o in observations:
        serp[o["query_id"]].update(json.loads(o.get("serp_domains") or "[]"))
    cited: dict[str, set] = defaultdict(set)
    for c in citations:
        if c.get("engine") == "ai_overviews" and c.get("domain"):
            cited[c["query_id"]].add(c["domain"])

    pairs = hits = total = 0
    for q, cset in cited.items():
        if cset and serp.get(q):
            pairs += 1
            hits += len(cset & serp[q])
            total += len(cset)
    verdict = None
    if pairs >= 3 and total:
        verdict = ("The AI Overviews mostly cite pages that already rank organically, so SEO "
                   "carries over here." if hits / total >= 0.5 else
                   "The AI Overviews mostly cite pages outside the organic results, so ranking "
                   "alone will not earn citations here.")
    return {"queries_compared": pairs, "cited_domains": total, "also_ranking_organically": hits,
            "overlap_pct": round(100 * hits / total, 1) if total else None, "verdict": verdict}
