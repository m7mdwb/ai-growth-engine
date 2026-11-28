"""Local dashboard: one HTML page and a few JSON endpoints.

    uvicorn web.app:app --port 3010   ->   http://127.0.0.1:3010

Collections run on a background thread and the page polls /api/status.
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aeo import analyze, config, db, report  # noqa: E402
from aeo.engines import ENGINE_LABELS, ENGINES  # noqa: E402

app = FastAPI(title="AI growth engine")
INDEX = Path(__file__).parent / "static" / "index.html"
LOCAL_HOSTS = ["127.0.0.1", "localhost"]

# DNS rebinding: a page on another name that resolves to 127.0.0.1 is refused by Host.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)


@app.middleware("http")
async def refuse_cross_origin_writes(request: Request, call_next):
    """CSRF: a POST from another site is a simple request, so check its Origin. No Origin = not a browser form.

    The Origin must equal scheme, host and port of this very request, so another local app on
    127.0.0.1:8000 cannot write to this one on 3010."""
    origin = request.headers.get("origin")
    if request.method not in ("GET", "HEAD", "OPTIONS") and origin is not None:
        if origin.lower() != f"{request.url.scheme}://{request.headers.get('host', '')}".lower():
            return JSONResponse({"error": "cross-origin request refused"}, status_code=403)
    return await call_next(request)

# One job at a time: a collection, a lead batch or a lookup. `stages` streams a live trace.
_state: dict = {"running": False, "log": [], "step": 0, "steps": 0, "stages": []}
_lock = threading.Lock()

KEYS = [("ANTHROPIC_API_KEY", "Claude engine, lead drafts, recommendations"),
        ("APIFY_TOKEN", "Google AI Overviews, ChatGPT and Perplexity apps, LinkedIn lookups"),
        ("GEMINI_API_KEY", "Gemini engine with Google Search grounding"),
        ("SERPER_API_KEY", "Finds the LinkedIn profile behind a name and email")]


@app.get("/")
def index() -> FileResponse:
    return FileResponse(INDEX)


@app.get("/api/config")
def api_config() -> JSONResponse:
    # Presence only. A key value never reaches the browser.
    return JSONResponse({"keys": [{"name": n, "present": bool(os.getenv(n)), "unlocks": w}
                                  for n, w in KEYS]})


@app.get("/api/runs")
def api_runs() -> JSONResponse:
    with db.session() as conn:
        return JSONResponse(db.runs(conn))


@app.get("/api/report")
def api_report(run_id: int | None = None) -> JSONResponse:
    with db.session() as conn:
        return JSONResponse(report.build_report(conn, config.load(), run_id))


@app.get("/api/trend")
def api_trend() -> JSONResponse:
    with db.session() as conn:
        return JSONResponse(report.trend(conn, config.load()))


@app.post("/api/recommendations")
def api_recommendations(run_id: int | None = None) -> JSONResponse:
    """Writes and stores fresh recommendations for a run. One model call."""
    from aeo import recommend
    cfg = config.load()
    with db.session() as conn:
        r = report.build_report(conn, cfg, run_id)
        if r.get("empty"):
            return JSONResponse({"empty": True})
        rid = r["run"]["id"]
        out = recommend.build(r["benchmark"], r["source_gap"], r["seo"], r["summary"], cfg,
                              db.rows_for_run(conn, "citations", rid))
        if not out.get("error"):
            db.save_recommendations(conn, rid, out)
    return JSONResponse(out)


@app.post("/api/adhoc")
def api_adhoc(payload: dict) -> JSONResponse:
    """Ask one query live on every enabled engine. Never stored: the benchmark set stays fixed."""
    q = str((payload or {}).get("query") or "").strip()[:300]
    if not q:
        return JSONResponse({"error": "no query"}, status_code=400)
    if not _claim(steps=0):
        return JSONResponse({"error": "another job is running"}, status_code=409)
    cfg, out = config.load(), []
    try:
        for name in (n for n in ENGINES if cfg.engine_enabled(n)):
            label = ENGINE_LABELS[name]
            _stage(f"asking {label}")
            res = ENGINES[name](q, cfg)
            obs = analyze.classify(res, cfg)
            _stage(f"{label}: {obs['status']}" + (f", {len(obs['citations'])} citations"
                                                  if res.is_live else ", declared seam"), replace=True)
            out.append({"engine": name, "label": label, "live": res.is_live, "status": obs["status"],
                        "note": obs["note"], "error": obs["error"], "answer": res.answer[:2500],
                        "citations": obs["citations"]})
    finally:
        _release()
    return JSONResponse({"query": q, "results": out})


@app.post("/api/run")
def api_run() -> JSONResponse:
    from aeo.engines import ENGINE_KEYS
    from aeo.run import collect
    if not any(os.getenv(k) for k in ENGINE_KEYS.values()):
        return JSONResponse({"started": False, "reason": "No engine has an API key, so a run "
                             "would measure nothing. Add ANTHROPIC_API_KEY, APIFY_TOKEN or "
                             "GEMINI_API_KEY to .env."})
    return _start(lambda progress: collect(on_progress=progress))


@app.post("/api/leads/run")
def api_leads_run() -> JSONResponse:
    from aeo import leads
    if not os.getenv("ANTHROPIC_API_KEY"):
        return JSONResponse({"started": False, "reason": "No ANTHROPIC_API_KEY, so the batch would "
                             "replace the drafted sample run with undrafted rows."})
    return _start(lambda progress: leads.collect(on_progress=progress))


@app.get("/api/status")
def api_status() -> JSONResponse:
    with _lock:
        return JSONResponse({**_state, "log": _state["log"][-60:]})


@app.post("/api/export")
def api_export() -> JSONResponse:
    path = report.export(config.ROOT / "out" / "report.html")
    return JSONResponse({"path": path.relative_to(config.ROOT).as_posix()})


@app.get("/api/leads")
def api_leads() -> JSONResponse:
    with db.session() as conn:
        return JSONResponse(report.leads_payload(conn))


@app.post("/api/leads/one")
def api_lead_one(payload: dict) -> JSONResponse:
    """Look up one person through the same pipeline as the batch, appended to the latest run."""
    from aeo import leads as L
    p = payload or {}
    email = str(p.get("email") or "").strip()
    if "@" not in email:
        return JSONResponse({"error": "a work email is required; its domain is what the "
                                      "record is checked against"}, status_code=400)
    fit = L.load_fit()
    known = {r["signal"] for r in fit.icp["intent"]}
    lead = {"email": email, "first_name": str(p.get("first_name") or "").strip(),
            "last_name": str(p.get("last_name") or "").strip(), "source": "manual_lookup",
            "signals": [s for s in p.get("signals") or [] if s in known]}
    if not _claim(steps=1):
        return JSONResponse({"error": "another job is running"}, status_code=409)
    try:
        with db.session() as conn:
            prev = db.latest_lead_run_id(conn)
            prev_run = db.lead_run(conn, prev) if prev else None
        # Rows scored under a different policy never share a run.
        append_to = prev if prev_run and prev_run.get("fit_hash") == fit.fit_hash else None
        run_id = L.collect(fit=fit, samples=[lead], run_id=append_to, on_note=_stage)
        with db.session() as conn:
            row = db.leads(conn, run_id)[-1]
        row["intent"] = L.intent_points(row["breakdown"])
        return JSONResponse({"run_id": run_id, "lead": row})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
    finally:
        _release()


def _claim(steps: int) -> bool:
    with _lock:
        if _state["running"]:
            return False
        _state.update(running=True, log=[], step=0, steps=steps, stages=[])
        return True


def _release() -> None:
    with _lock:
        _state["running"] = False


def _stage(msg: str, replace: bool = False) -> None:
    with _lock:
        if replace and _state["stages"]:
            _state["stages"][-1] = msg
        else:
            _state["stages"].append(msg)


def _start(job) -> JSONResponse:
    if not _claim(steps=0):
        return JSONResponse({"started": False, "reason": "another job is running"})

    def progress(ev: dict) -> None:
        with _lock:
            if ev["event"] == "run_started":
                _state["steps"] = ev["steps"]
            elif ev["event"] == "result":
                _state["step"] = ev["step"]
                _state["log"].append(ev)

    def worker() -> None:
        try:
            job(progress)
        except Exception as exc:  # noqa: BLE001 - shown in the run log
            with _lock:
                _state["log"].append({"event": "error", "message": f"{type(exc).__name__}: {exc}"})
        finally:
            _release()

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse({"started": True})
