"""Offline checks for the local app's request guards. No keys, no network."""

from fastapi.testclient import TestClient

from web.app import app

client = TestClient(app, base_url="http://127.0.0.1:3010")
BAD = {"query": ""}   # a POST the app answers with 400 before it does any work


def test_cross_origin_post_is_refused():
    assert client.post("/api/adhoc", json=BAD, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/adhoc", json=BAD, headers={"Origin": "http://127.0.0.1.evil.example"}).status_code == 403
    assert client.post("/api/adhoc", json=BAD, headers={"Origin": "null"}).status_code == 403


def test_same_origin_and_no_origin_posts_pass():
    assert client.post("/api/adhoc", json=BAD).status_code == 400
    assert client.post("/api/adhoc", json=BAD, headers={"Origin": "http://127.0.0.1:3010"}).status_code == 400
    both = {"Origin": "http://localhost:3010", "Host": "localhost:3010"}
    assert client.post("/api/adhoc", json=BAD, headers=both).status_code == 400


def test_origin_must_match_the_scheme_host_and_port_of_the_request():
    for origin in ("http://localhost:8000", "http://127.0.0.1:8000", "http://localhost:3010", "https://127.0.0.1:3010"):
        assert client.post("/api/adhoc", json=BAD, headers={"Origin": origin}).status_code == 403


def test_foreign_host_header_is_refused():
    assert client.get("/api/config", headers={"Host": "attacker.example"}).status_code == 400
    assert client.get("/api/config").status_code == 200


def test_export_returns_a_relative_path(monkeypatch):
    from web import app as web_app
    monkeypatch.setattr(web_app.report, "export", lambda p: p)
    r = client.post("/api/export").json()
    assert r["path"] == "out/report.html"
