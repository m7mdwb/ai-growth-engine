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
