"""Offline checks for the AI-visibility analysis. No keys, no network."""

from aeo import analyze, config, recommend
from aeo.engines import EngineResult

CFG = config.load()


def _ans(text, cites=(), live=True, error=None):
    return EngineResult("claude", live, answer=text, error=error,
                        citations=[{"url": u, "domain": d, "title": ""} for u, d in cites])


def test_cited_mentioned_absent_unmeasured():
    cited = analyze.classify(_ans("Try the Bilance app.", [("https://bilanceapp.com/x", "bilanceapp.com")]), CFG)
    assert cited["status"] == "cited" and cited["citations"][0]["is_owned"] == 1
    assert analyze.classify(_ans("Bilance is a budgeting app."), CFG)["status"] == "mentioned"
    assert analyze.classify(_ans("Keep your balance positive with YNAB."), CFG)["status"] == "absent"
    assert analyze.classify(_ans("", live=True), CFG)["status"] == "unmeasured"
    assert analyze.classify(_ans("x", error="HTTP 500"), CFG)["status"] == "unmeasured"
    assert analyze.classify(EngineResult("chatgpt", False, note="seam"), CFG)["status"] == "unmeasured"


def test_ambiguous_term_needs_context():
    assert analyze.classify(_ans("Rocni bilance spolecnosti byla kladna."), CFG)["status"] == "absent"
    assert analyze.classify(_ans("Bilance syncs your bank and sorts spending."), CFG)["status"] == "mentioned"


def test_competitor_aliases_and_rank():
    obs = analyze.classify(_ans("You Need A Budget leads, then Emma, then Bilance. Your wallet stays safe."), CFG)
    assert [c["name"] for c in obs["competitors"]] == ["YNAB", "Emma"]
    assert obs["brand_rank"] == 3


def _obs(qid, status, engine="claude", live=1, error=None):
    return {"query_id": qid, "engine": engine, "status": status, "is_live": live, "error": error}


def test_benchmark_counts_and_excludes_unmeasured_and_controls():
    obs = [_obs("q01", "mentioned"), _obs("q02", "absent"), _obs("q03", "unmeasured", live=0),
           _obs("q04", "unmeasured", error="boom"), _obs("c01", "cited")]
    b = analyze.benchmark(obs, CFG)
    assert (b["appear_in"], b["out_of"], b["measured"]) == (1, 10, 2)
    assert "q03" in b["unmeasured"] and "q04" in b["unmeasured"]


def test_score_holds_out_unmeasurable_components():
    obs = [_obs("q01", "absent")]
    b = analyze.benchmark(obs, CFG)
    s = analyze.score(b, analyze.summarise(obs, [], []), obs, CFG)
    assert s["out_of"] == 70 and s["earned"] == 0
    assert {c["key"] for c in s["excluded"]} == {"citation_share", "answer_rank"}


def test_source_kinds():
    assert analyze.classify_domain("blog.bilanceapp.com", CFG) == "owned"
    assert analyze.classify_domain("apps.apple.com", CFG) == "review_platform"
    assert analyze.classify_domain("ynab.com", CFG) == "competitor_owned"
    assert analyze.classify_domain("someblog.net", CFG) == "editorial"
    assert analyze.classify_domain("quicken.com", CFG) == "vendor"


def test_seo_overlap_uses_ai_overviews_citations_only():
    obs = [{"query_id": "q01", "serp_domains": '["a.com", "b.com"]'}]
    cits = [{"query_id": "q01", "engine": "ai_overviews", "domain": "a.com"},
            {"query_id": "q01", "engine": "claude", "domain": "c.com"}]
    s = analyze.seo_overlap(obs, cits)
    assert (s["cited_domains"], s["also_ranking_organically"]) == (1, 1)


def test_evidence_check_flags_domains_not_in_the_run():
    out = {"recommendations": [{"title": "t", "evidence": ["nerdwallet.com cited 4 times", "41 citations"]}]}
    chk = recommend.check_evidence(out, CFG, [{"domain": "nerdwallet.com"}])
    assert chk["domains_checked"] == 1 and chk["unsupported"] == []
    out["recommendations"][0]["evidence"].append("fake-review-site.com has 3")
    assert [u["domain"] for u in recommend.check_evidence(out, CFG, [{"domain": "nerdwallet.com"}])["unsupported"]] == ["fake-review-site.com"]


def test_collect_refuses_a_run_with_no_keys(monkeypatch):
    import pytest
    from aeo import run
    for k in ("ANTHROPIC_API_KEY", "APIFY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(RuntimeError):
        run.collect(CFG)
