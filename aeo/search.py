"""Web search for the lead engine: Serper first, Exa as the fallback.

Serper is real Google, so `site:` queries behave as typed. A result is only ever a
candidate; leads.py reconciles it against the email before anything is scored.
"""

from __future__ import annotations

import os

import httpx

_WARNED: set[str] = set()
_DISABLED: set[str] = set()   # a provider that failed stays off for the rest of the process


class QueryRejected(Exception):
    """Serper refuses some single queries ("pattern not allowed for free accounts"); the key still works."""


def _warn(msg: str) -> None:
    if msg not in _WARNED:
        _WARNED.add(msg)
        print(f"    search: {msg}", flush=True)


def _post(url: str, body: dict, key_header: str, key_env: str) -> dict:
    resp = httpx.post(url, json=body, timeout=25,
                      headers={key_header: os.environ[key_env], "Content-Type": "application/json"})
    if resp.status_code == 400:
        raise QueryRejected(resp.text[:120])
    resp.raise_for_status()
    return resp.json() or {}


def _serper(query: str, count: int) -> list[dict]:
    data = _post("https://google.serper.dev/search", {"q": query, "num": min(count, 20)},
                 "X-API-KEY", "SERPER_API_KEY")
    return [{"url": x["link"], "title": x.get("title") or "", "snippet": x.get("snippet") or ""}
            for x in data.get("organic") or [] if x.get("link")]


def _exa(query: str, count: int) -> list[dict]:
    data = _post("https://api.exa.ai/search", {"query": query, "numResults": min(count, 25),
                                               "type": "auto"}, "x-api-key", "EXA_API_KEY")
    return [{"url": x["url"], "title": x.get("title") or "", "snippet": x.get("snippet") or ""}
            for x in data.get("results") or [] if x.get("url")]


_BACKENDS = {"SERPER_API_KEY": ("serper", _serper), "EXA_API_KEY": ("exa", _exa)}


def search(query: str, count: int = 10) -> list[dict]:
    """[{url, title, snippet}]. Empty on any failure; never raises."""
    for key_env, (name, fn) in _BACKENDS.items():
        if not os.getenv(key_env) or name in _DISABLED:
            continue
        try:
            hits = fn(query, count)
        except QueryRejected as e:
            _warn(f"{name} refused a query: {str(e)[:90]}")
            continue
        except Exception as e:  # noqa: BLE001
            _DISABLED.add(name)
            _warn(f"{name} off for this run: {type(e).__name__}: {str(e)[:100]}")
            continue
        if hits:
            return hits
    return []
