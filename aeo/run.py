"""The collector: queries x engines x repeats, each answer classified and stored.

    python -m aeo.run                       # one full collection
    python -m aeo.run --limit 2 --engine claude   # a cheap rehearsal
"""

from __future__ import annotations

import argparse
import sys
from typing import Callable

from . import analyze, config, db, pricing
from .engines import ENGINE_KEYS, ENGINES

Progress = Callable[[dict], None]


def collect(cfg: config.Config | None = None, *, label: str = "manual",
            on_progress: Progress = lambda ev: None, limit: int | None = None,
            only_engine: str | None = None) -> int:
    """Walk the contract and store every answer. A `--limit` run is stored too, and its
    benchmark honestly reports the skipped queries as unmeasured."""
    cfg = cfg or config.load()
    engine_names = [n for n in ENGINES if cfg.engine_enabled(n)
                    and (only_engine is None or n == only_engine)]
    if not any(config.env(ENGINE_KEYS.get(n, "")) for n in engine_names):
        # A run of nothing but seams would become the latest run and hide the last real one.
        raise RuntimeError("no enabled engine has its API key, so nothing would be measured")
    units = [(q, cfg.repeats_for(q)) for q in cfg.queries[:limit or None]]
    total_steps = sum(r for _, r in units) * len(engine_names)
    max_usd = float(cfg.run.get("max_usd") or 0) or None
    stop_note = None

    with db.session() as conn:
        run_id = db.start_run(conn, label=label, query_set_hash=cfg.query_set_hash,
                              engines=",".join(engine_names))
        on_progress({"event": "run_started", "run_id": run_id, "steps": total_steps})

        step, spent = 0, 0.0
        for query, repeats in units:
            for engine_name in engine_names:
                for n in range(1, repeats + 1):
                    if max_usd and spent >= max_usd:
                        stop_note = f"stopped at the ${max_usd:.2f} spend cap after {step} steps"
                        break
                    step += 1
                    result = ENGINES[engine_name](query.text, cfg)
                    obs = analyze.classify(result, cfg)
                    cost = pricing.cost_usd(result.usage) if result.usage else result.cost_usd
                    spent += cost or 0.0
                    db.record_observation(conn, run_id, {
                        "query_id": query.id, "query_text": query.text, "intent": query.intent,
                        "engine": engine_name, "is_live": int(result.is_live), "repeat_n": n,
                        "status": obs["status"], "brand_rank": obs["brand_rank"],
                        "answer_chars": obs["answer_chars"],
                        "answer_excerpt": obs["answer_excerpt"] or obs["note"],
                        "error": obs["error"], "serp_domains": obs["serp_domains"],
                        "usage": result.usage, "cost_usd": cost,
                    })
                    keys = {"query_id": query.id, "engine": engine_name, "repeat_n": n}
                    db.record_rows(conn, "citations", run_id,
                                   [{**c, **keys} for c in obs["citations"]],
                                   ("query_id", "engine", "repeat_n", "domain", "url", "is_owned"))
                    db.record_rows(conn, "competitors", run_id,
                                   [{**c, **keys} for c in obs["competitors"]],
                                   ("query_id", "engine", "repeat_n", "name", "rank"))
                    conn.commit()   # per observation, so an interrupted run keeps what it paid for
                    on_progress({"event": "result", "step": step, "steps": total_steps,
                                 "query": query.text, "engine": engine_name, "repeat": n,
                                 "status": obs["status"], "live": bool(result.is_live),
                                 "citations": len(obs["citations"]),
                                 "spent_usd": round(spent, 4)})

        db.finish_run(conn, run_id, notes=stop_note)

    on_progress({"event": "run_finished", "run_id": run_id, "note": stop_note})
    return run_id


def main() -> int:
    ap = argparse.ArgumentParser(description="Run one AI-visibility collection.")
    ap.add_argument("--label", default="manual")
    ap.add_argument("--limit", type=int, help="only the first N queries")
    ap.add_argument("--engine", help="only this engine, e.g. claude")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    def echo(ev: dict) -> None:
        if args.quiet:
            return
        if ev["event"] == "run_started":
            print(f"run {ev['run_id']}: {ev['steps']} steps", flush=True)
        elif ev["event"] == "result":
            print(f"  [{ev['step']:>3}/{ev['steps']}] {ev['engine']:<13} {ev['status']:<10} "
                  f"{ev['citations']:>2} cites  ${ev['spent_usd']:>6.3f}  {ev['query'][:44]}"
                  f"{'' if ev['live'] else '  [seam]'}", flush=True)
        elif ev["event"] == "run_finished" and ev.get("note"):
            print(ev["note"], flush=True)

    run_id = collect(label=args.label, on_progress=echo, limit=args.limit, only_engine=args.engine)
    with db.session() as conn:
        c = db.run_cost(conn, run_id)
    print(f"\ndone. run_id={run_id}  cost ${c['usd']:.4f} over {c['calls']} billed calls, "
          f"{c['inp']:,} in / {c['out']:,} out tokens, {c['searches']} web searches")
    return 0


if __name__ == "__main__":
    sys.exit(main())
