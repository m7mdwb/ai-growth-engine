"""What a call cost, read from the response's usage block rather than estimated.

Web search results are injected into the input, so a one-line query can reach the
model as 30,000+ input tokens. Estimating from the visible answer misses most of it.
Prices are USD per million tokens, from the Anthropic pricing page.
"""

from __future__ import annotations

from datetime import date

PRICES: dict[str, tuple[float, float]] = {   # (input, output)
    "claude-opus-5": (5.00, 25.00),
    "claude-sonnet-5": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
}
SONNET_INTRO_UNTIL = date(2026, 8, 31)   # Sonnet 5 launch pricing, so old runs price correctly
SONNET_INTRO = (2.00, 10.00)
WEB_SEARCH_PER_1K = 10.00
CACHE_WRITE_MULT = 1.25
CACHE_READ_MULT = 0.10


def rates(model: str, on: date | None = None) -> tuple[float, float]:
    on = on or date.today()
    if model.startswith("claude-sonnet-5") and on <= SONNET_INTRO_UNTIL:
        return SONNET_INTRO
    for key, price in PRICES.items():
        if model.startswith(key):
            return price
    # An unknown model is priced as the dearest one, so a spend cap can never read it as free.
    return max(PRICES.values())


def usage_of(resp) -> dict:
    """Usage numbers off a Messages response. Never raises: it runs inside a paid collection."""
    u = getattr(resp, "usage", None)
    if u is None:
        return {}
    st = getattr(u, "server_tool_use", None)
    return {
        "model": getattr(resp, "model", None),
        "input_tokens": getattr(u, "input_tokens", 0) or 0,
        "output_tokens": getattr(u, "output_tokens", 0) or 0,
        "cache_write_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
        "cache_read_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
        "web_searches": (getattr(st, "web_search_requests", 0) or 0) if st else 0,
    }


def cost_usd(usage: dict, on: date | None = None) -> float:
    if not usage:
        return 0.0
    inp, out = rates(usage.get("model") or "", on)
    per_in = inp / 1_000_000
    return round(
        usage.get("input_tokens", 0) * per_in
        + usage.get("output_tokens", 0) * out / 1_000_000
        + usage.get("cache_write_tokens", 0) * per_in * CACHE_WRITE_MULT
        + usage.get("cache_read_tokens", 0) * per_in * CACHE_READ_MULT
        + usage.get("web_searches", 0) * WEB_SEARCH_PER_1K / 1000,
        6,
    )
