"""SQLite store. One file, no server.

`runs.query_set_hash` records which measurement contract a run used.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    label           TEXT    NOT NULL DEFAULT 'manual',
    query_set_hash  TEXT,
    engines         TEXT,
    notes           TEXT
);

CREATE TABLE IF NOT EXISTS observations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    query_id        TEXT    NOT NULL,
    query_text      TEXT    NOT NULL,
    intent          TEXT,
    engine          TEXT    NOT NULL,
    is_live         INTEGER NOT NULL DEFAULT 1,
    repeat_n        INTEGER NOT NULL DEFAULT 1,
    status          TEXT    NOT NULL,          -- cited | mentioned | absent | unmeasured
    brand_rank      INTEGER,
    answer_chars    INTEGER,
    answer_excerpt  TEXT,
    error           TEXT,
    serp_domains    TEXT,                      -- JSON list; only AI Overviews exposes a SERP
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    web_searches    INTEGER,
    cost_usd        REAL
);

CREATE TABLE IF NOT EXISTS citations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    query_id        TEXT    NOT NULL,
    engine          TEXT    NOT NULL,
    repeat_n        INTEGER NOT NULL DEFAULT 1,
    domain          TEXT    NOT NULL,
    url             TEXT,
    is_owned        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS competitors (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    query_id        TEXT    NOT NULL,
    engine          TEXT    NOT NULL,
    repeat_n        INTEGER NOT NULL DEFAULT 1,
    name            TEXT    NOT NULL,
    rank            INTEGER
);

CREATE TABLE IF NOT EXISTS recommendations (
    run_id          INTEGER PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    created_at      TEXT    NOT NULL,
    payload         TEXT    NOT NULL           -- JSON, as returned by recommend.build
);

CREATE TABLE IF NOT EXISTS lead_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    fit_hash        TEXT,
    notes           TEXT
);

CREATE TABLE IF NOT EXISTS leads (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL REFERENCES lead_runs(id) ON DELETE CASCADE,
    email           TEXT    NOT NULL,
    name            TEXT,
    company         TEXT,
    domain          TEXT,
    source          TEXT,
    enriched        INTEGER NOT NULL DEFAULT 0,
    industry        TEXT,
    headcount       INTEGER,
    seniority       TEXT,
    job_function    TEXT,
    title           TEXT,
    score           INTEGER,
    breakdown       TEXT,                       -- JSON: every point and where it came from
    route           TEXT    NOT NULL,
    route_why       TEXT,
    sla_minutes     INTEGER,
    disqualified    TEXT,
    message         TEXT,
    evidence        TEXT,                       -- JSON: facts the draft used
    error           TEXT,
    linkedin_url    TEXT,
    headcount_growth TEXT,                      -- NULL = not yet measured
    reconciliation  TEXT,                       -- JSON
    unknowns        TEXT,                       -- JSON: enrichment fields we never got
    gaps            TEXT,                       -- JSON: scoring factors we could not measure
    pain_points     TEXT,                       -- JSON: model inference, labelled as such
    trace           TEXT,                       -- JSON: what the lookup did
    cost_usd        REAL
);

-- One row per company sighting; headcount growth needs two of them.
CREATE TABLE IF NOT EXISTS company_snapshots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    domain          TEXT    NOT NULL,
    observed_at     TEXT    NOT NULL,
    headcount       INTEGER,
    company_name    TEXT,
    source          TEXT    NOT NULL DEFAULT 'linkedin'
);

CREATE INDEX IF NOT EXISTS ix_leads_run   ON leads(run_id);
CREATE INDEX IF NOT EXISTS ix_snap_domain ON company_snapshots(domain, observed_at);
CREATE INDEX IF NOT EXISTS ix_obs_run     ON observations(run_id);
CREATE INDEX IF NOT EXISTS ix_cit_run     ON citations(run_id);
CREATE INDEX IF NOT EXISTS ix_comp_run    ON competitors(run_id);
"""

_JSON_COLS = {"breakdown": "[]", "evidence": "[]", "unknowns": "[]", "gaps": "[]",
              "pain_points": "[]", "trace": "[]", "reconciliation": "{}"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    demo = path.parent / "demo.db"
    if not path.exists() and demo.exists() and path != demo:
        # A fresh clone works on a copy, so the tracked demo file is never written to.
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(demo, path)
        print(f"seeded {path.name} from the shipped demo database")
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # A lead lookup during a long collection otherwise fails the collector with "database is locked".
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def session(path: Path | None = None):
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def _insert(conn: sqlite3.Connection, table: str, row: dict) -> int:
    cols = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    return int(conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})",
                            list(row.values())).lastrowid)


# --- AI visibility: writes

def start_run(conn, *, label="manual", query_set_hash=None, engines=None) -> int:
    return _insert(conn, "runs", {"started_at": now(), "label": label,
                                  "query_set_hash": query_set_hash, "engines": engines})


def finish_run(conn, run_id: int, notes: str | None = None) -> None:
    conn.execute("UPDATE runs SET finished_at = ?, notes = ? WHERE id = ?", (now(), notes, run_id))


def record_observation(conn, run_id: int, obs: dict) -> None:
    usage = obs.get("usage") or {}
    _insert(conn, "observations", {
        "run_id": run_id, "query_id": obs["query_id"], "query_text": obs["query_text"],
        "intent": obs.get("intent"), "engine": obs["engine"],
        "is_live": int(obs.get("is_live", 1)), "repeat_n": int(obs.get("repeat_n", 1)),
        "status": obs["status"], "brand_rank": obs.get("brand_rank"),
        "answer_chars": obs.get("answer_chars"), "answer_excerpt": obs.get("answer_excerpt"),
        "error": obs.get("error"), "serp_domains": json.dumps(obs.get("serp_domains") or []),
        "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
        "web_searches": usage.get("web_searches"), "cost_usd": obs.get("cost_usd"),
    })


def record_rows(conn, table: str, run_id: int, rows: list[dict], cols: tuple[str, ...]) -> None:
    for r in rows:
        _insert(conn, table, {"run_id": run_id, **{c: r.get(c) for c in cols}})


def save_recommendations(conn, run_id: int, payload: dict) -> None:
    conn.execute("INSERT OR REPLACE INTO recommendations (run_id, created_at, payload) "
                 "VALUES (?,?,?)", (run_id, now(), json.dumps(payload, ensure_ascii=False)))


# --- AI visibility: reads

def latest_run_id(conn) -> int | None:
    row = conn.execute("SELECT id FROM runs WHERE finished_at IS NOT NULL "
                       "ORDER BY started_at DESC, id DESC LIMIT 1").fetchone()
    return int(row["id"]) if row else None


def runs(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM runs WHERE finished_at IS NOT NULL ORDER BY started_at, id")]


def rows_for_run(conn, table: str, run_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        f"SELECT * FROM {table} WHERE run_id = ? ORDER BY id", (run_id,))]


def run_cost(conn, run_id: int) -> dict:
    r = conn.execute(
        "SELECT COUNT(*) calls, COALESCE(SUM(input_tokens),0) inp, "
        " COALESCE(SUM(output_tokens),0) out, COALESCE(SUM(web_searches),0) searches, "
        " COALESCE(SUM(cost_usd),0) usd "
        "FROM observations WHERE run_id = ? AND cost_usd IS NOT NULL", (run_id,)).fetchone()
    return {**dict(r), "usd": round(r["usd"], 4)}


def recommendations(conn, run_id: int) -> dict | None:
    row = conn.execute("SELECT payload, created_at FROM recommendations WHERE run_id = ?",
                       (run_id,)).fetchone()
    return {**json.loads(row["payload"]), "created_at": row["created_at"]} if row else None


# --- Lead engine

def start_lead_run(conn, *, fit_hash: str | None = None) -> int:
    return _insert(conn, "lead_runs", {"started_at": now(), "fit_hash": fit_hash})


def finish_lead_run(conn, run_id: int, notes: str | None = None) -> None:
    conn.execute("UPDATE lead_runs SET finished_at = ?, notes = ? WHERE id = ?",
                 (now(), notes, run_id))


_LEAD_COLS = ("email", "name", "company", "domain", "source", "industry", "headcount",
              "seniority", "job_function", "title", "score", "route", "route_why",
              "sla_minutes", "disqualified", "message", "error", "linkedin_url",
              "headcount_growth", "cost_usd")


def record_lead(conn, run_id: int, lead: dict) -> int:
    row = {"run_id": run_id, "enriched": int(lead.get("enriched", 0)),
           **{c: lead.get(c) for c in _LEAD_COLS},
           **{c: json.dumps(lead.get(c) or json.loads(empty)) for c, empty in _JSON_COLS.items()}}
    return _insert(conn, "leads", row)


def record_snapshot(conn, *, domain: str, headcount: int | None, company_name: str | None,
                    source: str = "linkedin") -> None:
    _insert(conn, "company_snapshots", {"domain": domain, "observed_at": now(),
                                        "headcount": headcount, "company_name": company_name,
                                        "source": source})


def prior_snapshot(conn, domain: str, min_age_days: int = 7) -> dict | None:
    """Newest snapshot at least `min_age_days` old; closer readings differ by scraper noise."""
    row = conn.execute(
        "SELECT * FROM company_snapshots WHERE domain = ? AND headcount IS NOT NULL "
        "AND observed_at <= ? ORDER BY observed_at DESC LIMIT 1",
        (domain, _days_ago(min_age_days))).fetchone()
    return dict(row) if row else None


def _days_ago(days: int) -> str:
    from datetime import timedelta
    return (datetime.now(timezone.utc) - timedelta(days=int(days))).isoformat(timespec="seconds")


def latest_lead_run_id(conn) -> int | None:
    row = conn.execute("SELECT id FROM lead_runs WHERE finished_at IS NOT NULL "
                       "ORDER BY started_at DESC, id DESC LIMIT 1").fetchone()
    return int(row["id"]) if row else None


def lead_run(conn, run_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM lead_runs WHERE id = ?", (run_id,)).fetchone()
    return dict(row) if row else None


def leads(conn, run_id: int) -> list[dict]:
    out = []
    for d in rows_for_run(conn, "leads", run_id):
        for col, empty in _JSON_COLS.items():
            try:
                d[col] = json.loads(d.get(col) or empty)
            except (TypeError, ValueError):
                d[col] = json.loads(empty)
        out.append(d)
    return out
