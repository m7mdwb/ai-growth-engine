"""Every paid third-party call, and the per-run caps on it.

Three layers: a call counter per provider, Apify's own server-side
`max_total_charge_usd`, and a timeout per call. Hitting a cap raises and is reported,
because a capped run that quietly returns fewer results looks like a thin day.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal


class BudgetExhausted(RuntimeError):
    """The run hit a cap. The caller must report it."""


class ActorRefused(RuntimeError):
    """The actor succeeded but its dataset holds a refusal instead of data.

    harvestapi answers a plan limit with a one-item dataset like {"error": "Free users
    are limited to 20 runs"}; read as data, every field maps to None and the lead looks thin.
    """


@dataclass
class Budget:
    """One per run, so a web request never inherits the previous request's spend."""

    apify_calls: int = 8
    serper_calls: int = 12
    apify_usd_per_call: Decimal = Decimal("0.10")

    spent_apify: int = 0
    spent_serper: int = 0
    apify_usd: float = 0.0       # summed from each run's own usage report
    log: list[str] = field(default_factory=list)

    def take_apify(self, what: str) -> None:
        if self.spent_apify >= self.apify_calls:
            raise BudgetExhausted(f"Apify cap reached ({self.apify_calls} calls) before {what}")
        self.spent_apify += 1
        self.log.append(f"apify {self.spent_apify}/{self.apify_calls}: {what}")

    def take_serper(self, what: str) -> None:
        if self.spent_serper >= self.serper_calls:
            raise BudgetExhausted(f"Serper cap reached ({self.serper_calls} queries) before {what}")
        self.spent_serper += 1
        self.log.append(f"serper {self.spent_serper}/{self.serper_calls}: {what}")

    def summary(self) -> dict:
        return {
            "apify": {"used": self.spent_apify, "cap": self.apify_calls,
                      "usd": round(self.apify_usd, 4)},
            "serper": {"used": self.spent_serper, "cap": self.serper_calls},
        }


def apify_call(actor: str, run_input: dict, budget: Budget, *, what: str,
               timeout_s: int = 240, max_usd: Decimal | None = None) -> list[dict]:
    """One actor run, no retry. Adds the run's billed USD to `budget.apify_usd`."""
    from apify_client import ApifyClient

    budget.take_apify(what)
    client = ApifyClient(os.environ["APIFY_TOKEN"])
    run = client.actor(actor).call(
        run_input=run_input,
        run_timeout=timedelta(seconds=timeout_s),   # apify-client 3.x name; `timeout_secs` is gone
        # Some actors reject a ceiling below their own minimum (google-search-scraper: $0.50).
        max_total_charge_usd=max_usd or budget.apify_usd_per_call,
        logger=None,
    )
    if not run:
        return []
    budget.apify_usd += _settled_usd(client, run)
    if not run.default_dataset_id:
        return []
    items = list(client.dataset(run.default_dataset_id).iterate_items())

    if len(items) == 1 and isinstance(items[0], dict):
        only = items[0]
        if set(only) <= {"error", "message", "status", "query", "input"} and (
                only.get("error") or only.get("message")):
            raise ActorRefused(str(only.get("error") or only.get("message"))[:200])
    return items


def _settled_usd(client, run) -> float:
    """Pay-per-event charges land seconds after call() returns; poll until the cost stops moving."""
    import time
    usd = float(run.usage_total_usd or 0.0)
    for _ in range(6):
        time.sleep(2)
        now = float((client.run(run.id).get() or run).usage_total_usd or 0.0)
        if now == usd and now > 0.0001:
            break
        usd = now
    return usd


def serper_search(query: str, budget: Budget, *, what: str, count: int = 5) -> list[dict]:
    """A counted search. Raises only on the budget, never on a provider failure."""
    from . import search

    budget.take_serper(what)
    return search.search(query, count=count)
