"""Recommendation dedup: remember what we already suggested, per user, so the
next "뭐 먹지" doesn't re-offer something they just rejected.

Why this exists (2026-08-22 log): one user asked for a food recommendation six
times in five minutes, each reply re-stating a constraint the bot had already
been told (salad, flour-based food, etc.) because nothing tracked *what had
already been suggested this session* — only the standing preference facts,
which get diluted in a single soft-instruction block (see app/graph.py). This
module is the storage/parsing half of the fix; intent detection
(`_is_recommendation_request`) and prompt wiring live in app/graph.py since
they're graph-specific and already have sibling helpers there
(`_needs_recall`, `_asks_room_log_evidence`).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from app.boss.db import get_conn

RECENT_RECOMMENDATION_LIMIT = 15
RECENT_RECOMMENDATION_WINDOW_DAYS = 7

# Bot recommendation replies are almost always a numbered list, e.g.
# "1. 샤브샤브 - 건강하고 든든해". Grab the item name up to the first dash/colon
# separator (or end of line if there isn't one).
_ITEM_LINE_RE = re.compile(r"^\s*\d+[.)]\s*([^\n\-–—:]+)", re.MULTILINE)


def recommendation_user_key(sender: str, user_id: int | None) -> str:
    """Stable key for a user's recommendation history.

    Must not key on `sender` alone: nicknames in this room change daily (see
    app/user_identity.py — members embed their body weight in their nickname
    and edit it constantly), so a nickname-keyed history would silently reset
    every time someone renames. With a stable `user_id` (Iris webhook) we key
    on that; the legacy `POST /chat` bridge and the `langgraph dev` playground
    never carry one, so we fall back to `sender` there — dedup just won't
    survive a rename on those paths, same tradeoff the fact-memory system
    already accepts (see fact_where in app/user_identity.py).
    """
    return str(user_id) if user_id is not None else sender


def parse_recommended_items(reply_text: str) -> list[str]:
    """Pull item names out of a numbered-list recommendation reply.

    Regex only, no extra LLM call — this runs on every recommendation turn and
    must stay cheap (per task scope). A reply that isn't a numbered list yields
    nothing, which just means that turn isn't tracked for dedup.
    """
    items: list[str] = []
    for m in _ITEM_LINE_RE.finditer(reply_text or ""):
        item = re.sub(r"\s+", " ", m.group(1).strip())
        if item:
            items.append(item)
    return items


def record_recommendations(room_id: int, user_key: str, items: list[str], now_iso: str) -> None:
    """Best-effort insert: dedup history is a nice-to-have, never worth failing
    the reply path over (same posture as record_alias in app/user_identity.py)."""
    if not items or not user_key:
        return
    try:
        with get_conn() as conn:
            conn.executemany(
                "INSERT INTO recent_recommendation (room_id, user_key, item, created_at) "
                "VALUES (?, ?, ?, ?)",
                [(room_id, user_key, item, now_iso) for item in items],
            )
    except Exception:
        pass


def get_recent_recommendations(
    room_id: int,
    user_key: str,
    limit: int = RECENT_RECOMMENDATION_LIMIT,
    window_days: int = RECENT_RECOMMENDATION_WINDOW_DAYS,
) -> list[str]:
    """Most-recent-first, deduped list of items recommended to this user in
    this room within the last `window_days`. No separate cleanup scheduler —
    old rows just age out of every query's window (scope: dedup only)."""
    if not user_key:
        return []
    cutoff = (datetime.now() - timedelta(days=window_days)).isoformat()
    try:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT item FROM recent_recommendation "
                "WHERE room_id=? AND user_key=? AND created_at>=? "
                "ORDER BY created_at DESC LIMIT ?",
                (room_id, user_key, cutoff, limit),
            ).fetchall()
    except Exception:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for r in rows:
        item = str(r["item"])
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out
