"""Build data/demo.db and docs/report.html from the working database, then check both.

The demo database is built fresh, never copied whole: it gets one collection run
and one lead run, and the lead run may contain only the fictional samples from
config/leads.yaml. Anything else aborts the build.

    python scripts/make_demo_db.py              # latest collection + latest lead run
    python scripts/make_demo_db.py --run 1 --lead-run 2
    python scripts/make_demo_db.py --check      # check the shipped files only
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from aeo import db, leads, report  # noqa: E402
from aeo.config import DB_PATH  # noqa: E402

DEMO = ROOT / "data" / "demo.db"
REPORT = ROOT / "docs" / "report.html"
EMAIL_RE = re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _sample_emails() -> set[str]:
    return {s["email"].lower() for s in leads.load_fit().samples}


def _cols(conn: sqlite3.Connection, table: str) -> str:
    return ", ".join(r[1] for r in conn.execute(f"PRAGMA main.table_info({table})"))


def build(src: Path, run_id: int | None, lead_run_id: int | None) -> None:
    with sqlite3.connect(src) as s:
        run_id = run_id or s.execute("SELECT MAX(id) FROM runs WHERE finished_at IS NOT NULL").fetchone()[0]
        lead_run_id = lead_run_id or s.execute(
            "SELECT MAX(id) FROM lead_runs WHERE finished_at IS NOT NULL").fetchone()[0]
        emails = {r[0].lower() for r in s.execute("SELECT email FROM leads WHERE run_id = ?", (lead_run_id,))}
    if not run_id or not lead_run_id:
        raise SystemExit("need one finished collection run and one finished lead run")
    extra = emails - _sample_emails()
    if extra:
        raise SystemExit(f"lead run {lead_run_id} holds {len(extra)} row(s) that are not fictional samples; refusing")

    for p in (DEMO, DEMO.with_name("demo.db-wal"), DEMO.with_name("demo.db-shm")):
        p.unlink(missing_ok=True)
    conn = sqlite3.connect(DEMO)
    conn.executescript(db.SCHEMA)
    conn.execute("ATTACH DATABASE ? AS src", (str(src),))
    for table, key, rid in (("runs", "id", run_id), ("observations", "run_id", run_id),
                            ("citations", "run_id", run_id), ("competitors", "run_id", run_id),
                            ("recommendations", "run_id", run_id), ("lead_runs", "id", lead_run_id),
                            ("leads", "run_id", lead_run_id)):
        cols = _cols(conn, table)
        conn.execute(f"INSERT INTO main.{table} ({cols}) SELECT {cols} FROM src.{table} WHERE {key} = ?", (rid,))
    conn.commit()
    conn.execute("DETACH DATABASE src")
    conn.close()

    report.export(REPORT, db_path=DEMO)   # redacted by default

    conn = sqlite3.connect(DEMO)
    conn.execute("PRAGMA journal_mode = DELETE")   # db.connect switched it to WAL
    conn.execute("DELETE FROM sqlite_sequence")   # its counts reveal how many rows were deleted
    conn.commit()
    conn.execute("VACUUM")
    conn.close()
    print(f"built {DEMO.name} from run {run_id} and lead run {lead_run_id}, and {REPORT.relative_to(ROOT)}")


def check() -> int:
    """Reads the shipped bytes, not the code that wrote them."""
    problems = []
    if not DEMO.exists() or not REPORT.exists():
        return print("missing data/demo.db or docs/report.html") or 1
    blob = DEMO.read_bytes()
    html = REPORT.read_bytes()
    if blob[18:20] != b"\x01\x01":
        problems.append("demo.db is not in rollback-journal mode")

    ro = sqlite3.connect(f"file:{DEMO.as_posix()}?mode=ro", uri=True)
    shipped = {r[0].lower() for r in ro.execute("SELECT email FROM leads")}
    ro.close()
    if shipped - _sample_emails():
        problems.append(f"lead rows that are not samples: {sorted(shipped - _sample_emails())}")

    sample_domains = tuple(e.split("@")[1] for e in _sample_emails())
    for name, data in (("demo.db", blob), ("report.html", html)):
        if b"linkedin.com/in/" in data:
            problems.append(f"{name}: a LinkedIn profile URL")
        for m in EMAIL_RE.findall(data):
            addr = m.decode("utf-8", "replace")
            # Database records run together, so the match can run past the domain: compare its start.
            if not addr.lower().split("@")[1].startswith(sample_domains):
                problems.append(f"{name}: an address outside the sample domains: {addr}")

    # Name parts and mailboxes of every non-sample lead in any local working database.
    for other in sorted((ROOT / "data").glob("*.db")):
        if other == DEMO:
            continue
        o = sqlite3.connect(f"file:{other.as_posix()}?mode=ro", uri=True)
        try:
            rows = o.execute("SELECT name, email FROM leads").fetchall()
        except sqlite3.OperationalError:
            rows = []
        o.close()
        for name, email in rows:
            if (email or "").lower() in _sample_emails():
                continue
            for tok in re.split(r"[\s._-]+", f"{name or ''} {(email or '').split('@')[0]}"):
                if len(tok) >= 4 and re.search(rb"\b" + re.escape(tok.encode()) + rb"\b", blob + html, re.I):
                    problems.append(f"a token from {other.name} appears in the shipped files: {tok}")

    if problems:
        print("FAIL\n  " + "\n  ".join(sorted(set(problems))))
        return 1
    print(f"clean: {DEMO.name} ({DEMO.stat().st_size // 1024} KB) and {REPORT.name} "
          f"({REPORT.stat().st_size // 1024} KB) hold only the fictional samples")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="only check the shipped files")
    ap.add_argument("--src", type=Path, default=DB_PATH, help="working database to copy from")
    ap.add_argument("--run", type=int, help="collection run id (default: latest)")
    ap.add_argument("--lead-run", type=int, help="lead run id (default: latest)")
    a = ap.parse_args()
    if not a.check:
        build(a.src, a.run, a.lead_run)
    return check()


if __name__ == "__main__":
    raise SystemExit(main())
