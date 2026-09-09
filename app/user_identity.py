"""Stable user identity (Iris `user_id`) and nickname history.

Why this exists: members of this room write their current body weight into
their KakaoTalk nickname and change it daily — one person produced 20 distinct
`sender` strings ("곧 유부남(79.76)" → … → "곧 유부남(71.75)"). Per-user facts in
the `user_profile` Chroma collection were keyed on that nickname, so every
rename silently orphaned everything the bot had learned (11 dietary
constraints, in the worst observed case).

Iris's webhook payload carries a stable `json.user_id`. This module records
every (room, user_id, nickname) sighting in the `user_alias` table so fact
lookups can ask for "every name this person ever used in this room" instead of
just the current one, and writes a `user_key` metadata field on new facts so
future lookups don't need the alias detour at all.

Everything degrades to the old nickname-only behaviour when `user_id` is None
(legacy `POST /chat` bridge, `langgraph dev` playground, tests).
"""

from __future__ import annotations

from app.boss.db import get_conn


def record_alias(room_id: int, user_id: int | None, sender: str, now_iso: str) -> None:
    """Upsert one (room, user, nickname) sighting, refreshing `last_seen`.

    Best-effort: identity bookkeeping must never break the reply path, and
    without a `user_id` there is nothing stable to record.
    """
    if user_id is None or not sender:
        return
    try:
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO user_alias (room_id, user_id, sender, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(room_id, user_id, sender) DO UPDATE SET
                    last_seen=excluded.last_seen
                """,
                (room_id, user_id, sender, now_iso, now_iso),
            )
    except Exception:
        pass


def get_aliases(room_id: int, user_id: int | None) -> list[str]:
    """Every nickname this user_id has used in this room, most recent first."""
    if user_id is None:
        return []
    try:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT sender FROM user_alias WHERE room_id=? AND user_id=? "
                "ORDER BY last_seen DESC",
                (room_id, user_id),
            ).fetchall()
        return [str(r["sender"]) for r in rows if r["sender"]]
    except Exception:
        return []


def find_user_id(room_id: int, sender: str) -> int | None:
    """Reverse lookup: which user_id most recently answered to this nickname.

    Used when all we have is a name someone typed in a question ("허재승 알레르기
    뭐였지?") — that name may be an older nickname of a member who has since
    renamed. Returns None on an empty/legacy `user_alias` table, which keeps
    the caller on the old sender-only path.
    """
    if not sender:
        return None
    try:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT user_id FROM user_alias WHERE room_id=? AND sender=? "
                "ORDER BY last_seen DESC LIMIT 1",
                (room_id, sender),
            ).fetchone()
        return int(row["user_id"]) if row else None
    except Exception:
        return None


def fact_keys(room_id: int, sender: str, user_id: int | None) -> list[str]:
    """The nickname set a fact lookup for this user should match.

    Always includes the current `sender` so a stale/empty alias table can't
    hide facts that were just written.
    """
    names = [n for n in get_aliases(room_id, user_id) if n]
    if sender and sender not in names:
        names.append(sender)
    return names


def fact_where(
    room_id: int,
    sender: str,
    user_id: int | None,
    aliases: list[str] | None = None,
) -> dict:
    """Chroma `where` filter matching one user's facts across renames.

    Facts written after this change carry `user_key` (= str(user_id)); legacy
    and pre-rename facts only carry the nickname they were stored under, so we
    OR in every alias we know for that user. Two people sharing one nickname in
    the same room would cross-match, which KakaoTalk makes unlikely and which
    the `user_key` clause avoids for all new facts.
    """
    room = {"room_id": str(room_id)}
    if user_id is None:
        # Legacy/playground path: unchanged single-nickname lookup.
        return {"$and": [room, {"sender": sender}]}
    names = aliases if aliases is not None else fact_keys(room_id, sender, user_id)
    names = [n for n in dict.fromkeys(names) if n]
    if not names:
        return {"$and": [room, {"user_key": str(user_id)}]}
    return {
        "$and": [
            room,
            {"$or": [{"user_key": str(user_id)}, {"sender": {"$in": names}}]},
        ]
    }
