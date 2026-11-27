"""Offline checks for the lead engine, using the fictional samples. No keys, no network."""

import pytest

from aeo import db, enrich, leads

FIT = leads.load_fit()
SAMPLES = {s["email"].split("@")[1].split(".")[0]: s for s in FIT.samples}


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with db.session(tmp_path / "t.db") as c:
        yield c


def test_every_sample_route(conn):
    got = {k: leads.process(s, FIT, FIT.budget(), conn) for k, s in SAMPLES.items()}
    assert {k: r["route"] for k, r in got.items()} == {
        "northwind-analytics": "hot", "larkfield-commerce": "warm",
        "brightpath-studio": "disqualified", "kestrel-freight": "needs_review",
        "fjordline-software": "revisit_6mo"}
    hot = got["northwind-analytics"]
    assert hot["score"] == sum(r["points"] for r in hot["breakdown"])
    assert "declared seam" in hot["error"] and hot["message"] is None


def test_fit_without_intent_cannot_go_hot(conn):
    r = leads.process(SAMPLES["larkfield-commerce"], FIT, FIT.budget(), conn)
    assert r["score"] >= 70 and leads.intent_points(r["breakdown"]) < 25 and r["route"] == "warm"


def test_unmeasured_factors_are_gaps_not_zeroes(conn):
    r = leads.process(SAMPLES["fjordline-software"], FIT, FIT.budget(), conn)
    factors = {g["factor"] for g in r["gaps"]}
    assert {"Headcount growth", "Intent", "Revenue"} <= factors
    assert all(row["points"] > 0 for row in r["breakdown"])


def test_word_boundary_match():
    assert not leads._match("no internal training capability", ["intern"])
    assert leads._match("Summer intern", ["intern"])


def test_reconcile_verdicts():
    person = {"first_name": "Maya", "last_name": "Lindqvist"}
    co = {"name": "Northwind", "website": "https://www.northwind.example"}
    assert enrich.reconcile(person, co, "northwind.example", "maya.lindqvist")["verdict"] == "verified"
    assert enrich.reconcile({"first_name": "Omar", "last_name": "Haddad"}, co, "northwind.example",
                            "maya.lindqvist")["verdict"] == "mismatch"
    assert enrich.reconcile({}, co, "northwind.example", "maya")["verdict"] == "unconfirmed"
    assert enrich.reconcile(person, {"name": "Other", "website": "other.example"},
                            "northwind.example", "maya")["verdict"] == "mismatch"


def test_personal_mailbox_makes_no_lookup(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a paid call was made")
    monkeypatch.setattr(enrich, "serper_search", boom)
    rec = enrich.enrich({"email": "someone@gmail.com"}, FIT.budget())
    assert not rec["enriched"] and "company" in rec["unknowns"]


def test_growth_needs_a_second_reading(conn):
    assert leads.growth(conn, "a.example", 100, "A", FIT)["known"] is False
    conn.execute("UPDATE company_snapshots SET observed_at = '2020-01-01T00:00:00+00:00'")
    g = leads.growth(conn, "a.example", 115, "A", FIT)
    assert g["known"] and g["pct"] == 15.0 and g["label"] == "growing fast"


def test_missing_keys_are_a_declared_seam(conn, monkeypatch):
    for k in ("SERPER_API_KEY", "EXA_API_KEY", "APIFY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    r = leads.process({"email": "a.b@real-company.example", "first_name": "A", "last_name": "B"},
                      FIT, FIT.budget(), conn)
    assert r["route"] == "needs_review" and "no lookup was made" in r["route_why"]


def _keys(monkeypatch):
    monkeypatch.setenv("SERPER_API_KEY", "x")
    monkeypatch.setenv("APIFY_TOKEN", "x")
    monkeypatch.setattr(enrich, "find_profile", lambda *a, **k: {"url": None, "query": "q"})
    monkeypatch.setattr(enrich, "find_company_page", lambda *a, **k: None)


def test_company_scrape_failure_is_a_seam_and_budget_still_propagates(conn, monkeypatch):
    from aeo.cost import BudgetExhausted
    _keys(monkeypatch)
    lead = {"email": "a.b@real-company.example", "first_name": "A", "last_name": "B"}

    def fail(*a, **k):
        raise TimeoutError("read timed out")
    monkeypatch.setattr(enrich, "scrape_company", fail)
    r = leads.process(lead, FIT, FIT.budget(), conn)
    assert r["route"] == "needs_review" and "TimeoutError" in r["route_why"]

    def cap(*a, **k):
        raise BudgetExhausted("cap")
    monkeypatch.setattr(enrich, "scrape_company", cap)
    with pytest.raises(BudgetExhausted):
        leads.process(lead, FIT, FIT.budget(), conn)


def test_a_strangers_profile_cannot_disqualify_the_lead(conn):
    # The namesake works at another company that is below the headcount floor.
    s = {**SAMPLES["kestrel-freight"],
         "fixture": {"person": {"first_name": "Daniel", "last_name": "Weber", "title": "Director"},
                     "company": {"name": "Tiny Co", "website": "https://tiny.example", "headcount": 3}}}
    assert leads.process(s, FIT, FIT.budget(), conn)["route"] == "needs_review"


def test_free_mail_still_disqualifies(conn):
    r = leads.process({"email": "someone@gmail.com"}, FIT, FIT.budget(), conn)
    assert r["route"] == "disqualified"


def test_matching_company_with_nothing_to_compare_is_not_verified():
    co = {"name": "Northwind", "website": "https://www.northwind.example"}
    assert enrich.reconcile({"first_name": "Omar", "last_name": "Haddad"}, co, "northwind.example",
                            "jd")["verdict"] == "unconfirmed"
    assert enrich.reconcile({"title": "CEO"}, co, "northwind.example", "maya.lindqvist")["verdict"] == "unconfirmed"


def test_names_are_normalised_like_the_mailbox():
    assert enrich.name_matches_mailbox({"first_name": "Søren", "last_name": "Kjær"}, "soren.kjaer")
    assert enrich.name_matches_mailbox({"first_name": "Anna", "last_name": "Smith-Jones"}, "asmithjones")
    assert enrich.name_matches_mailbox({"first_name": "Łukasz", "last_name": "Weiß"}, "weiss")
    assert enrich.name_matches_mailbox({"first_name": "José", "last_name": "Núñez"}, "jose.nunez")
    assert enrich.name_matches_mailbox({"first_name": "Omar", "last_name": "Haddad"}, "maya.l") is False


def test_vice_president_scores_as_leader_and_president_as_exec():
    seniority = FIT.icp["seniority"]
    assert leads._first_rule("Vice President, Sales", seniority)["label"] == "leader"
    assert leads._first_rule("Vice President of Marketing", seniority)["label"] == "leader"
    assert leads._first_rule("President", seniority)["label"] == "exec"
    assert leads._first_rule("Founder and VP Sales", seniority)["label"] == "exec"
    assert leads._first_rule("Vice President, Sales", FIT.icp["function"])["label"] == "Adjacent"
