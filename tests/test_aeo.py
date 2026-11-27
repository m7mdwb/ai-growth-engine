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


def test_earlier_ambiguous_mention_sets_the_brand_rank():
    # "Bilance" next to "budget" comes before YNAB; the alias "Bilance app" only comes after it.
    obs = analyze.classify(_ans("Bilance is a fine budget tool. YNAB is bigger. See the Bilance app."), CFG)
    assert obs["brand_rank"] == 1


def _fake_anthropic(monkeypatch, responses):
    from types import SimpleNamespace as NS
    import anthropic
    queue = [NS(content=b, stop_reason=s, model="claude-sonnet-5",
                usage=NS(input_tokens=1, output_tokens=1, server_tool_use=None)) for b, s in responses]
    client = NS(messages=NS(create=lambda **k: queue.pop(0)))
    monkeypatch.setattr(anthropic, "Anthropic", lambda **k: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")


def _search():
    from types import SimpleNamespace as NS
    return NS(type="web_search_tool_result", content=[NS(url="https://a.example/x", title="A")])


def _text(t):
    from types import SimpleNamespace as NS
    return NS(type="text", text=t, citations=[NS(url="https://b.example/y", title="B")])


def test_pause_turn_keeps_both_turns(monkeypatch):
    from aeo import engines
    _fake_anthropic(monkeypatch, [([_search(), _text("Part one.")], "pause_turn"), ([_text("Part two.")], "end_turn")])
    r = engines.claude("q", CFG)
    assert "Part one." in r.answer and "Part two." in r.answer
    assert {c["url"] for c in r.retrieved} == {"https://a.example/x"}
    assert {c["url"] for c in r.citations} == {"https://b.example/y"}


def test_second_pause_turn_is_unmeasured(monkeypatch):
    from aeo import engines
    _fake_anthropic(monkeypatch, [([_text("a")], "pause_turn"), ([_text("b")], "pause_turn")])
    r = engines.claude("q", CFG)
    assert r.error and analyze.classify(r, CFG)["status"] == "unmeasured"


def test_ai_overviews_payload_shapes(monkeypatch):
    from aeo import engines
    monkeypatch.setenv("APIFY_TOKEN", "x")
    good = [{"aiOverviews": [{"text": "Use Bilance app.", "sources": [{"url": "https://a.example"}]}]}]
    monkeypatch.setattr("aeo.cost.apify_call", lambda *a, **k: good)
    assert engines.ai_overviews("q", CFG).answer == "Use Bilance app."
    for bad in ([{"aiOverviews": ["not a dict"]}], ["not a dict"]):
        monkeypatch.setattr("aeo.cost.apify_call", lambda *a, bad=bad, **k: bad)
        r = engines.ai_overviews("q", CFG)   # must not raise
        assert not r.answer


def test_redacted_export_drops_the_scraped_strangers_name_and_error_text():
    import json
    from aeo import report
    row = {"id": 5, "email": "maya.lindqvist@northwind.example", "name": "Maya Lindqvist", "company": "Northwind",
           "domain": "northwind.example", "route": "needs_review",
           "linkedin_url": "https://linkedin.com/in/omar-haddad-1",
           "route_why": "Declared seam: person scraper refused: Omar Haddad linkedin.com/in/omar-haddad-1",
           "error": "BudgetExhausted: profile: Omar Haddad", "future_column": "Omar Haddad", "trace": ["Omar Haddad"],
           "reconciliation": {"verdict": "mismatch",
                              "on": "the company matches, but the profile is not this mailbox's owner",
                              "detail": "scraped 'Omar Haddad' at northwind.example"}}
    out = json.dumps(report._redact(row))
    assert "Omar" not in out and "Haddad" not in out and "future_column" not in out and "Maya" not in out
    mm = {**row, "route_why": "The profile found does not reconcile with the email: the company matches, "
          "but the profile is not this mailbox's owner. Probably a different person, so it goes to a human."}
    assert "Probably a different person" in report._redact(mm)["route_why"]
