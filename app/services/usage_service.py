"""LLM/image usage tracking + lightweight rate limiting (SQLite-backed).

Records every model call's token usage and estimated cost into `llm_usage`,
and enforces per-scope quotas via `usage_counter`. Pricing is approximate
(USD per 1M tokens, or per image) — adjust PRICING as OpenAI changes rates.
"""

from __future__ import annotations

from contextvars import ContextVar

from app.boss.db import get_conn
from app.boss.utils.week import now_kst
from app.dependencies import logger

# Approximate 2026 USD rates. (input_per_1m, output_per_1m) for token models;
# image models use a flat per-image cost in IMAGE_PRICING.
PRICING = {
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-5": (1.25, 10.00),
    "gpt-5-mini": (0.25, 2.00),
    "gpt-5-nano": (0.05, 0.40),
    # OpenAI pricing page, standard tier, short context (checked 2026-12-02).
    "gpt-5.4-mini": (0.75, 4.50),
    "gpt-5.4-nano": (0.20, 1.25),
    "gpt-5.6-luna": (0.20, 1.20),
    "gpt-6-luna": (0.10, 0.50),
    "gpt-6.1-terra": (1.00, 5.00),
    "gpt-6.1-sol": (2.00, 10.00),
    "gpt-6.2-sol": (2.00, 10.00),
    "o4-mini": (1.10, 4.40),
    # Open-weight models on OpenRouter (compat:, checked 2026-12-07). The same
    # models on a local server are recorded as local: and cost nothing.
    "qwen/qwen3.6-35b-a3b": (0.117, 0.878),
    "google/gemma-4-26b-a4b-it": (0.09, 0.30),
    "openai/gpt-oss-20b": (0.03, 0.13),
    # Non-OpenAI (only billed if explicitly configured via CHAT_MODEL/LLM_FALLBACK_MODEL).
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
}
IMAGE_PRICING = {
    "gpt-image-1": 0.04,
    # gpt-image-2 per 1024x1024 output by quality (third-party estimates from
    # OpenAI's calculator, not list prices). Plain key = unknown quality.
    "gpt-image-2": 0.053,
    "gpt-image-2:low": 0.006,
    "gpt-image-2:medium": 0.053,
    "gpt-image-2:high": 0.211,
    "gpt-image-1-mini": 0.005,
    "pollinations": 0.0,  # free provider
    "gemini-2.5-flash-image": 0.039,  # ~0.039/image; free tier available
}
# Cached-input rate per 1M tokens (OpenAI pricing page, checked 2026-12-03).
# A model missing here bills cached tokens at its full input rate.
CACHED_PRICING = {
    "gpt-4o": 1.25,
    "gpt-4o-mini": 0.075,
    "gpt-5.4-mini": 0.075,
    "gpt-6-luna": 0.01,
    "gpt-6.1-terra": 0.05,
    "gpt-6.1-sol": 0.10,
    "gpt-6.2-sol": 0.10,
}
# Responses API web_search tool: $10 per 1k calls on top of the tokens (the
# search results count as input tokens at the model's rate).
WEB_SEARCH_CALL_COST = 0.01
_DEFAULT_TOKEN_RATE = (2.50, 10.00)
_DEFAULT_IMAGE_COST = 0.01


def _price_key(model: str) -> str:
    """Strip a provider prefix ("anthropic:claude-x" -> "claude-x") and a
    dated suffix ("gpt-4o-2024-08-06" -> "gpt-4o") for table lookup."""
    name = (model or "").split(":", 1)[-1]
    if name in PRICING:
        return name
    import re

    base = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", name)
    if base in PRICING:
        return base
    for key in sorted(PRICING, key=len, reverse=True):
        if name.startswith(key):
            return key
    return name


# GPT-5.6 and later bill prompt tokens written to the cache at 1.25x the input rate
# (OpenAI prompt caching guide, checked 2026-12-07). gpt-6.1-terra accepts only the
# 24h cache retention (prompt_cache_retention="in_memory" is rejected, 2026-12-09).
# Which models: llm_factory.bills_cache_writes.
CACHE_WRITE_MULT = 1.25


def _token_cost(model: str, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0,
                cache_write_tokens: int = 0) -> float:
    """prompt_tokens includes cached and cache-write tokens, as OpenAI reports it.
    `local:` models (an OpenAI-compatible server on the LAN) cost nothing."""
    from app.llm_factory import bills_cache_writes

    if (model or "").startswith("local:"):
        return 0.0
    key = _price_key(model)
    rate_in, rate_out = PRICING.get(key, _DEFAULT_TOKEN_RATE)
    cached = min(max(cached_tokens, 0), prompt_tokens)
    written = min(max(cache_write_tokens, 0), prompt_tokens - cached)
    rate_cached = CACHED_PRICING.get(key, rate_in)
    rate_write = rate_in * CACHE_WRITE_MULT if bills_cache_writes(key) else rate_in
    return ((prompt_tokens - cached - written) * rate_in + cached * rate_cached + written * rate_write
            + completion_tokens * rate_out) / 1_000_000


def record_usage(
    kind: str,
    model: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    room_id: int | None = None,
    sender: str | None = None,
    cached_tokens: int = 0,
    extra_usd: float = 0.0,
    cache_write_tokens: int = 0,
) -> None:
    """extra_usd: per-call fees outside the token price (web search calls)."""
    try:
        cost = _token_cost(model, prompt_tokens, completion_tokens, cached_tokens, cache_write_tokens) + extra_usd
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO llm_usage (room_id, sender, kind, model, prompt_tokens, "
                "completion_tokens, cached_tokens, est_cost_usd, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (room_id, sender, kind, model, prompt_tokens, completion_tokens, cached_tokens,
                 cost, now_kst().isoformat()),
            )
    except Exception as e:
        logger.warning("record_usage failed: %s", e)


# Each reference image is billed as image input tokens (~1-2k tokens at $8/M).
REF_IMAGE_COST = 0.01
PAID_IMAGE_MODELS_PREFIX = ("gpt-image", "gemini")


# Who asked for the current turn. Image generators sit deep below the tools and
# do not get the room or sender, so record_image_usage reads them from here
# (set once per turn in chat_service.handle_chat; contextvars follow to_thread).
_REQUESTER: ContextVar[tuple[int | None, str | None]] = ContextVar("usage_requester",
                                                                  default=(None, None))


def set_requester(room_id: int | None, sender: str | None) -> None:
    _REQUESTER.set((room_id, sender))


def current_requester() -> tuple[int | None, str | None]:
    return _REQUESTER.get()


def record_image_usage(
    model: str, room_id: int | None = None, sender: str | None = None,
    quality: str | None = None, refs: int = 0,
) -> None:
    req_room, req_sender = _REQUESTER.get()
    room_id = room_id if room_id is not None else req_room
    sender = sender or req_sender
    try:
        cost = IMAGE_PRICING.get(f"{model}:{quality}") if quality else None
        if cost is None:
            cost = IMAGE_PRICING.get(model, _DEFAULT_IMAGE_COST)
        cost += REF_IMAGE_COST * refs
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO llm_usage (room_id, sender, kind, model, est_cost_usd, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (room_id, sender, "image_gen", model, cost, now_kst().isoformat()),
            )
    except Exception as e:
        logger.warning("record_image_usage failed: %s", e)


def record_message_usage(response, kind: str, model: str, room_id=None, sender=None) -> None:
    """Extract token usage from a LangChain AIMessage and record it."""
    meta = getattr(response, "usage_metadata", None) or {}
    details = meta.get("input_token_details") or {}
    # LangChain does not map cache writes yet; read them from the raw usage.
    raw = ((getattr(response, "response_metadata", None) or {}).get("token_usage") or {})
    written = (raw.get("prompt_tokens_details") or {}).get("cache_write_tokens") or 0
    record_usage(
        kind, model,
        int(meta.get("input_tokens", 0) or 0),
        int(meta.get("output_tokens", 0) or 0),
        room_id, sender,
        cached_tokens=int(details.get("cache_read", 0) or 0),
        cache_write_tokens=int(written),
    )


def spend_since_usd(days: int) -> float:
    """Our own tracked spend over the last `days` (no admin key needed)."""
    try:
        cutoff = (now_kst() - _days(days)).isoformat()
        with get_conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(est_cost_usd),0) s FROM llm_usage WHERE created_at >= ?",
                (cutoff,),
            ).fetchone()
        return float(row["s"] if row else 0.0)
    except Exception as e:
        logger.warning("spend_since failed: %s", e)
        return 0.0


def spend_breakdown(days: int) -> list[tuple[str, float]]:
    try:
        cutoff = (now_kst() - _days(days)).isoformat()
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT kind, COALESCE(SUM(est_cost_usd),0) s FROM llm_usage "
                "WHERE created_at >= ? GROUP BY kind ORDER BY s DESC",
                (cutoff,),
            ).fetchall()
        return [(r["kind"], float(r["s"])) for r in rows]
    except Exception:
        return []


def _days(n: int):
    from datetime import timedelta

    return timedelta(days=n)


def allow(scope_key: str, window_key: str, limit: int) -> bool:
    """Increment the counter for (scope, window); return False if over `limit`.
    limit <= 0 disables the check."""
    if limit <= 0:
        return True
    try:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT count FROM usage_counter WHERE scope_key=? AND window_key=?",
                (scope_key, window_key),
            ).fetchone()
            current = int(row["count"]) if row else 0
            if current >= limit:
                return False
            conn.execute(
                "INSERT INTO usage_counter (scope_key, window_key, count) VALUES (?,?,1) "
                "ON CONFLICT(scope_key, window_key) DO UPDATE SET count = count + 1",
                (scope_key, window_key),
            )
        return True
    except Exception as e:
        logger.warning("rate limit check failed (allowing): %s", e)
        return True


def paid_images_today() -> int:
    """Paid image generations recorded today (KST), for the bot-wide daily cap."""
    day = now_kst().strftime("%Y-%m-%d")
    try:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM llm_usage WHERE kind='image_gen' AND created_at >= ? "
                "AND (" + " OR ".join("model LIKE ?" for _ in PAID_IMAGE_MODELS_PREFIX) + ")",
                (day, *[f"{p}%" for p in PAID_IMAGE_MODELS_PREFIX]),
            ).fetchone()
        return int(row["n"])
    except Exception as e:
        logger.warning("paid image count failed: %s", e)
        return 0


def allow_image_gen(sender: str, limit: int) -> bool:
    day = now_kst().strftime("%Y-%m-%d")
    return allow(f"image_gen:{sender}", day, limit)


def allow_chat(room_id: int, limit: int) -> bool:
    minute = now_kst().strftime("%Y-%m-%dT%H:%M")
    return allow(f"chat:{room_id}", minute, limit)
