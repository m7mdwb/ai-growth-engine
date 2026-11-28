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
    from aeo.engines import ENGINE_KEYS
    for k in set(ENGINE_KEYS.values()):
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


def _fixture(name):
    import json
    from pathlib import Path
    return json.loads((Path(__file__).parent / "fixtures" / name).read_text(encoding="utf-8"))


def _apify_returns(monkeypatch, items):
    monkeypatch.setenv("APIFY_TOKEN", "x")
    monkeypatch.setattr("aeo.cost.apify_call", lambda *a, **k: items)


def test_chatgpt_app_counts_only_the_citations_section(monkeypatch):
    from aeo import engines
    items = _fixture("chatgpt_app.json")
    items[0]["sources"].append({"id": "9", "title": "More", "url": "https://more.example/x", "section": "more"})
    _apify_returns(monkeypatch, items)
    r = engines.ENGINES["chatgpt"]("q", CFG)
    assert [c["domain"] for c in r.citations] == ["budgetbakers.com", "ynab.com", "spendee.com", "toshl.com"]
    assert "more.example" in {c["domain"] for c in r.retrieved}
    obs = analyze.classify(r, CFG)
    assert obs["status"] == "absent" and {"YNAB", "Wallet by BudgetBakers"} <= {c["name"] for c in obs["competitors"]}


def test_perplexity_app_cites_only_the_numbered_sources(monkeypatch):
    from aeo import engines
    _apify_returns(monkeypatch, _fixture("perplexity_app.json"))
    r = engines.ENGINES["perplexity"]("q", CFG)
    assert [c["domain"] for c in r.citations] == ["bilanceapp.com", "getfinny.app", "monavio.app"]
    assert len(r.retrieved) == 5
    assert analyze.classify(r, CFG)["status"] == "cited"


def test_gemini_app_via_apify_and_empty_dataset(monkeypatch):
    from aeo import engines
    _apify_returns(monkeypatch, _fixture("gemini_app.json"))
    cfg = config.Config(raw={**CFG.raw, "engines": {"gemini": {"via": "apify"}}}, queries=CFG.queries)
    r = engines.gemini("q", cfg)
    assert r.engine == "gemini" and len(r.citations) == 3 and "Spendee" in r.answer
    _apify_returns(monkeypatch, [])
    assert analyze.classify(engines.gemini("q", cfg), CFG)["status"] == "unmeasured"


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def _gemini_http(monkeypatch, responses):
    import time
    import httpx
    calls, slept = [], []
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setattr(httpx, "post", lambda url, **k: calls.append(k["headers"]) or responses.pop(0))
    monkeypatch.setattr(time, "sleep", slept.append)
    return calls, slept


def test_gemini_api_grounding_payload(monkeypatch):
    from aeo import engines
    calls, _ = _gemini_http(monkeypatch, [_Resp(200, _fixture("gemini_api.json"))])
    r = engines.gemini("q", CFG)
    assert "x-goog-api-key" in calls[0] and r.cost_usd == 0.0 and not r.usage
    assert [c["domain"] for c in r.citations] == ["bilanceapp.com", "ynab.com", ""]
    assert analyze.classify(r, CFG)["status"] == "cited"


def test_gemini_429_waits_only_when_told_how_long(monkeypatch):
    from aeo import engines
    quota = {"error": {"code": 429, "message": "quota", "details": [{"@type": "type.googleapis.com/google.rpc.Help"}]}}
    calls, slept = _gemini_http(monkeypatch, [_Resp(429, quota), _Resp(429, quota)])
    r = engines.gemini("q", CFG)
    assert len(calls) == 2 and slept == [5.0] and "no Google Search grounding quota" in r.error
    rate = {"error": {"code": 429, "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "7s"}]}}
    calls, slept = _gemini_http(monkeypatch, [_Resp(429, rate), _Resp(200, _fixture("gemini_api.json"))])
    assert engines.gemini("q", CFG).answer and slept == [7.0]


def test_new_engines_are_seams_without_keys(monkeypatch):
    from aeo import engines
    for k in ("APIFY_TOKEN", "GEMINI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    for name in ("chatgpt", "perplexity", "gemini"):
        r = engines.ENGINES[name]("q", CFG)
        assert not r.is_live and r.note
