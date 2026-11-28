"""Engine adapters. Every engine returns an EngineResult, so the analysis never knows
which surface it is reading.

An engine without a credential is a declared seam: stored with is_live=0 and drawn
hatched, because "we did not measure" and "we measured and found nothing" differ.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import urlparse

from . import pricing
from .config import Config, env


@dataclass
class EngineResult:
    engine: str
    is_live: bool
    answer: str = ""
    citations: list[dict] = field(default_factory=list)   # what the answer cited: {url, domain, title}
    retrieved: list[dict] = field(default_factory=list)   # everything the search returned, cited or not
    serp: list[dict] = field(default_factory=list)        # organic results, AI Overviews only
    usage: dict = field(default_factory=dict)             # Anthropic token usage
    cost_usd: float | None = None                         # billed cost when there is no token usage
    error: str | None = None
    note: str | None = None                               # why a seam is a seam


def domain_of(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _cite(url: str, title: str | None) -> dict:
    return {"url": url, "domain": domain_of(url), "title": title or ""}


# Asked bare, the model may route web_search through code execution. Neither this nor the
# allowed_callers setting below names a brand or shapes the answer.
_DIRECT_SEARCH = "Answer the question directly using web search. Do not use the code execution tool."


def claude(query: str, cfg: Config) -> EngineResult:
    key = env("ANTHROPIC_API_KEY")
    if not key:
        return EngineResult("claude", False, note="no ANTHROPIC_API_KEY set")

    import anthropic

    ecfg = cfg.engines.get("claude", {})
    # Direct calls only: when the model runs the search from code execution, the answer has no citations.
    tool = {"type": "web_search_20260209", "name": "web_search", "max_uses": 5,
            "allowed_callers": ["direct"]}
    if ecfg.get("country"):
        tool["user_location"] = {"type": "approximate", "country": ecfg["country"]}
    client = anthropic.Anthropic(api_key=key)

    def ask(messages: list[dict]):
        return client.messages.create(
            model=ecfg.get("model", "claude-sonnet-5"),
            # Too low a ceiling cuts answers mid-list and biases every brand named late toward absent.
            max_tokens=int(ecfg.get("max_tokens", 4000)),
            system=_DIRECT_SEARCH, tools=[tool], messages=messages)

    msgs = [{"role": "user", "content": query}]
    usage: dict = {}
    blocks: list = []   # every turn's blocks: the first turn holds the searches the resume builds on
    try:
        resp = ask(msgs)
        blocks += list(resp.content)
        if resp.stop_reason == "pause_turn":   # a long server-tool turn; resume it once
            usage = pricing.usage_of(resp)
            resp = ask(msgs + [{"role": "assistant", "content": resp.content}])
            blocks += list(resp.content)
    except Exception as exc:  # noqa: BLE001 - a failed call is a recorded miss, not a crash
        return EngineResult("claude", True, error=f"{type(exc).__name__}: {exc}", usage=usage)

    usage = _add_usage(usage, pricing.usage_of(resp))
    if resp.stop_reason == "refusal":
        return EngineResult("claude", True, error="refused by safety classifier", usage=usage)
    if resp.stop_reason == "pause_turn":   # still paused after the one resume: the answer is incomplete
        return EngineResult("claude", True, error="still paused after one resume", usage=usage)

    text, cites, retrieved = [], {}, {}
    for block in blocks:
        if block.type == "text":
            text.append(block.text)
            for c in getattr(block, "citations", None) or []:
                if getattr(c, "url", None):
                    cites.setdefault(c.url, _cite(c.url, getattr(c, "title", None)))
        elif block.type == "web_search_tool_result":
            for item in getattr(block, "content", None) or []:
                if getattr(item, "url", None):
                    retrieved.setdefault(item.url, _cite(item.url, getattr(item, "title", None)))

    return EngineResult(
        "claude", True, answer="\n".join(text).strip(),
        citations=list(cites.values()), retrieved=list(retrieved.values()), usage=usage,
        note="answer truncated at max_tokens" if resp.stop_reason == "max_tokens" else None)


def _add_usage(a: dict, b: dict) -> dict:
    if not a:
        return b
    return {k: (a.get(k) or 0) + (b.get(k) or 0) if k != "model" else b.get(k) for k in b}


# Scraper output shapes drift, so several known keys are probed.
_AIO_KEYS = ("aiOverview", "ai_overview", "aiOverviews", "generativeAiOverview")


def ai_overviews(query: str, cfg: Config) -> EngineResult:
    if not env("APIFY_TOKEN"):
        return EngineResult("ai_overviews", False,
                            note="no APIFY_TOKEN set, so Google AI Overviews was not captured")

    from .cost import Budget, apify_call

    ecfg = cfg.engines.get("ai_overviews", {})
    budget = Budget(apify_calls=1)
    try:
        items = apify_call(
            "apify~google-search-scraper",
            {"queries": query, "resultsPerPage": 10, "maxPagesPerQuery": 1,
             "countryCode": ecfg.get("country", "us"), "languageCode": "en",
             "aiOverview": {"scrapeFullAiOverview": True}},   # without it, sources come back empty
            budget, what=f"AI Overviews: {query[:40]}", timeout_s=180,
            max_usd=Decimal("0.50"))   # the actor's minimum accepted ceiling, not the price
    except Exception as exc:  # noqa: BLE001
        return EngineResult("ai_overviews", True, error=f"{type(exc).__name__}: {exc}",
                            cost_usd=budget.apify_usd or None)
    cost = budget.apify_usd or None

    if not items:
        return EngineResult("ai_overviews", True, error="actor returned no items", cost_usd=cost)
    try:
        return _read_overview(items[0], cost)
    except Exception as exc:  # noqa: BLE001 - the scraper's shape drifts; a bad payload is a recorded miss
        return EngineResult("ai_overviews", True, error=f"unreadable payload: {type(exc).__name__}: {exc}",
                            cost_usd=cost)


def _read_overview(page: dict, cost) -> EngineResult:
    aio = next((page[k] for k in _AIO_KEYS if page.get(k)), None)
    if isinstance(aio, list):   # some scraper versions return a list of overviews
        aio = next((x for x in aio if isinstance(x, dict)), None)
    elif isinstance(aio, str):
        aio = {"text": aio}
    if not aio:
        # Google served no overview, or the scraper does not expose it. Either way nothing was read.
        return EngineResult("ai_overviews", False, cost_usd=cost,
                            note="no AI Overview in the scraper output for this query; "
                                 "not counted as an absence")

    answer = aio.get("content") or aio.get("text") or aio.get("markdown") or ""
    if isinstance(answer, list):
        answer = "\n".join(str(x) for x in answer)
    cites = {}
    for src in aio.get("sources") or aio.get("references") or aio.get("links") or []:
        url = src.get("url") if isinstance(src, dict) else str(src)
        if url:
            cites.setdefault(url, _cite(url, src.get("title") if isinstance(src, dict) else ""))
    serp = [{"rank": i, "url": u, "domain": domain_of(u), "title": (o.get("title") or "")[:120]}
            for i, o in enumerate(page.get("organicResults") or [], 1)
            if (u := o.get("url") or o.get("link"))]
    return EngineResult("ai_overviews", True, answer=str(answer).strip(),
                        citations=list(cites.values()), serp=serp, cost_usd=cost,
                        note=None if cites else "the scraper returned no source links for this "
                                                "overview, so it can be mentioned but not cited")


_GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def gemini(query: str, cfg: Config) -> EngineResult:
    """The Gemini API with Google Search grounding, or with `via: apify` the consumer Gemini app."""
    ecfg = cfg.engines.get("gemini", {})
    if ecfg.get("via") == "apify":
        return _app_answer("gemini", query, ecfg, "apify~gemini-search-scraper")
    key = env("GEMINI_API_KEY")
    if not key:
        return EngineResult("gemini", False, note="no GEMINI_API_KEY set")

    import time

    import httpx

    body = {"contents": [{"role": "user", "parts": [{"text": query}]}], "tools": [{"google_search": {}}]}
    url = _GEMINI_URL.format(model=ecfg.get("model", "gemini-3.5-flash"))
    for attempt in range(3):
        try:
            r = httpx.post(url, json=body, headers={"x-goog-api-key": key}, timeout=120)
        except httpx.HTTPError as exc:
            return EngineResult("gemini", True, error=f"{type(exc).__name__}: {exc}")
        if r.status_code not in (429, 500, 503) or attempt == 2:
            break
        delay = _retry_delay(r)
        if r.status_code == 429 and delay is None and attempt == 1:
            break   # a 429 with no retry delay is a quota, not a rate: waiting longer will not help
        time.sleep(min(delay or 5.0, 60.0))
    if r.status_code != 200:
        msg = (_json(r).get("error") or {}).get("message", "")[:160]
        why = (" (no retry delay: the key has no Google Search grounding quota; the free tier "
               "gives Gemini 3 models none)") if r.status_code == 429 and _retry_delay(r) is None else ""
        return EngineResult("gemini", True, error=f"HTTP {r.status_code}: {msg}{why}")
    try:
        return _read_gemini(_json(r))
    except Exception as exc:  # noqa: BLE001 - a bad payload is a recorded miss
        return EngineResult("gemini", True, error=f"unreadable payload: {type(exc).__name__}: {exc}")


def _json(r) -> dict:
    try:
        return r.json() or {}
    except ValueError:
        return {}


def _retry_delay(r) -> float | None:
    """Seconds from a google.rpc.RetryInfo detail ("17s"), or None when the 429 carries none."""
    for d in (_json(r).get("error") or {}).get("details") or []:
        if str(d.get("@type", "")).endswith("RetryInfo"):
            try:
                return float(str(d.get("retryDelay", "")).rstrip("s"))
            except ValueError:
                return None
    return None


def _read_gemini(data: dict) -> EngineResult:
    cand = (data.get("candidates") or [{}])[0]
    if cand.get("finishReason") not in (None, "STOP", "MAX_TOKENS"):
        return EngineResult("gemini", True, error=f"finishReason {cand['finishReason']}", cost_usd=0.0)
    text = "\n".join(p["text"] for p in (cand.get("content") or {}).get("parts") or []
                     if p.get("text") and not p.get("thought"))
    cites = {}
    for ch in (cand.get("groundingMetadata") or {}).get("groundingChunks") or []:
        web = ch.get("web") or {}
        if web.get("uri"):
            # The uri is a vertexaisearch redirect; Google puts the source's domain in the title.
            title = (web.get("title") or "").strip().lower()
            dom = title[4:] if title.startswith("www.") else title
            cites.setdefault(web["uri"], {"url": web["uri"], "title": web.get("title") or "",
                                          "domain": dom if "." in dom and " " not in dom else ""})
    # shortcut: priced as the free tier; a billed key needs token and grounding prices in pricing.py.
    return EngineResult("gemini", True, answer=text.strip(), citations=list(cites.values()), cost_usd=0.0,
                        note="answer truncated at the token limit"
                             if cand.get("finishReason") == "MAX_TOKENS" else None)


# Consumer ChatGPT, Perplexity and Gemini apps, read through Apify actors. These scrape a
# third party's UI: optional, they can break without notice, and the terms are a grey area.
# The official OpenAI and Perplexity APIs are the documented alternative, not built here.
_APP_ACTORS = {"chatgpt": "apify~chatgpt-search-scraper",
               "perplexity": "apify~perplexity-search-scraper"}


def _app_engine(name: str):
    def run(query: str, cfg: Config) -> EngineResult:
        return _app_answer(name, query, cfg.engines.get(name, {}), _APP_ACTORS[name])
    return run


def _app_answer(name: str, query: str, ecfg: dict, default_actor: str) -> EngineResult:
    if not env("APIFY_TOKEN"):
        return EngineResult(name, False, note=f"no APIFY_TOKEN set, so the {name} app was not read")

    from .cost import Budget, apify_call

    budget = Budget(apify_calls=1)
    try:
        items = apify_call(
            ecfg.get("actor") or default_actor,
            {"queries": query, "countryCode": ecfg.get("country", "us")},
            budget, what=f"{name}: {query[:40]}", timeout_s=300,
            max_usd=Decimal("0.50"))   # a ceiling, not the price: gemini-search-scraper's minimum
    except Exception as exc:  # noqa: BLE001
        return EngineResult(name, True, error=f"{type(exc).__name__}: {exc}",
                            cost_usd=budget.apify_usd or None)
    cost = budget.apify_usd or None
    if not items or not isinstance(items[0], dict):
        # A query the app did not answer goes to the actor's separate errors dataset.
        return EngineResult(name, True, error="actor returned no items", cost_usd=cost)
    return _read_app(name, items[0], cost)


def _read_app(name: str, item: dict, cost) -> EngineResult:
    text = str(item.get("text") or "").strip()
    sources = [s for s in item.get("sources") or [] if isinstance(s, dict) and s.get("url")]
    if any("section" in s for s in sources):
        # ChatGPT and Gemini: "citations" are in the answer; "attached" and "more" sit below it.
        cited = [s for s in sources if s.get("section") == "citations"]
    else:
        # Perplexity lists every source it read; the answer cites a subset as [n].
        marks = {int(n) for n in re.findall(r"\[(\d+)\]", text)}
        cited = [s for i, s in enumerate(sources, 1) if i in marks] if marks else sources
    return EngineResult(name, True, answer=text, cost_usd=cost,
                        citations=list({s["url"]: _cite(s["url"], s.get("title")) for s in cited}.values()),
                        retrieved=list({s["url"]: _cite(s["url"], s.get("title")) for s in sources}.values()))


ENGINES = {
    "claude": claude,
    "ai_overviews": ai_overviews,
    "chatgpt": _app_engine("chatgpt"),
    "perplexity": _app_engine("perplexity"),
    "gemini": gemini,
}

ENGINE_KEYS = {"claude": "ANTHROPIC_API_KEY", "ai_overviews": "APIFY_TOKEN", "chatgpt": "APIFY_TOKEN",
               "perplexity": "APIFY_TOKEN", "gemini": "GEMINI_API_KEY"}

ENGINE_LABELS = {
    "claude": "Claude",
    "ai_overviews": "Google AI Overviews",
    "chatgpt": "ChatGPT",
    "perplexity": "Perplexity",
    "gemini": "Gemini",
}
