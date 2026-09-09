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
    """Reverse lookup: which user_id has answered to this nickname.

    Used when all we have is a name someone typed in a question ("허재승 알레르기
    뭐였지?") — that name may be an older nickname of a member who has since
    renamed. Returns None both when the table knows nothing about the name
    (keeps the caller on the old sender-only path) *and* when more than one
    user_id has answered to it: nicknames get reused, and picking "whoever
    used it most recently" would silently resolve to the wrong person — wrong
    reads, and (via callers that route this into a delete filter) unrecoverable
    wrong deletes. Ambiguous means "don't know", not "guess".
    """
    if not sender:
        return None
    try:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT user_id FROM user_alias WHERE room_id=? AND sender=?",
                (room_id, sender),
            ).fetchall()
        if len(rows) != 1:
            return None
        return int(rows[0]["user_id"])
    except Exception:
        return None


def _shared_nicknames(room_id: int, senders: list[str]) -> set[str]:
    """Which of `senders` have been worn by more than one user_id in this room.

    A shared nickname is not identity evidence: OR-ing it into `fact_where`
    would surface a stranger's facts on read, and `forget_user_memory` /
    `_delete_my_facts` used to delete by that same OR'd filter, so it could
    destroy them too — that cross-contamination is the bug this function
    exists to close. Scoped to the caller's candidate names (a handful, not a
    table scan) and backed by the existing `idx_user_alias_sender` index, so
    this stays as cheap as the alias/find_user_id lookups already run per
    fact query.
    """
    if not senders:
        return set()
    try:
        placeholders = ",".join("?" for _ in senders)
        with get_conn() as conn:
            rows = conn.execute(
                f"SELECT sender FROM user_alias WHERE room_id=? AND sender IN ({placeholders}) "
                "GROUP BY sender HAVING COUNT(DISTINCT user_id) > 1",
                (room_id, *senders),
            ).fetchall()
        return {str(r["sender"]) for r in rows if r["sender"]}
    except Exception:
        # Fail closed: if we can't tell which names are ambiguous, treat every
        # candidate as ambiguous (narrow the alias set) rather than risk
        # OR-ing in a nickname that turns out to belong to someone else too.
        return set(senders)


def fact_keys(room_id: int, sender: str, user_id: int | None) -> list[str]:
    """The nickname set a fact lookup for this user should match.

    Includes the current `sender` (so a stale/empty alias table can't hide
    facts that were just written) plus every nickname `user_id` has worn in
    this room — *except* nicknames also worn by some other user_id, which are
    dropped even when one of them is the current `sender`. A shared nickname
    stops being identity evidence for anyone, current owner included: keeping
    it just for "current sender" would still cross-match the other person's
    facts. Trade-off (documented for `!기억`/`!기억삭제` callers too): a member
    whose current or past nickname is shared loses reach to any fact stored
    only under that nickname (pre-`user_key` facts); their `user_key`-tagged
    facts are unaffected since those match on user_id, not sender.
    """
    names = [n for n in get_aliases(room_id, user_id) if n]
    if sender and sender not in names:
        names.append(sender)
    shared = _shared_nicknames(room_id, names)
    return [n for n in names if n not in shared]


def fact_where(
    room_id: int,
    sender: str,
    user_id: int | None,
    aliases: list[str] | None = None,
) -> dict:
    """Chroma `where` filter matching one user's facts across renames.

    Facts written after this change carry `user_key` (= str(user_id)); legacy
    and pre-rename facts only carry the nickname they were stored under, so we
    OR in every alias we know for that user — except nicknames `fact_keys` has
    identified as shared with another user_id in this room, which are excluded
    so a renamed-into collision can't surface (read) a stranger's facts. This
    filter is read-oriented and still best-effort against unknown collisions
    (e.g. a shared nickname that hasn't been recorded as shared yet); for
    deletes, which can't be undone if that best effort is wrong, use
    `fact_where_for_delete` instead.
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


def fact_where_for_delete(room_id: int, sender: str, user_id: int | None) -> dict:
    """Chroma `where` filter for *deleting* one user's facts — deliberately
    narrower than `fact_where`.

    Reads can tolerate an occasional false positive (correctable, and now
    guarded by `_shared_nicknames`); deletes can't. So this filter never OR's
    in a nickname: with a `user_id`, match on `user_key` alone. The cost is
    that facts written before this user's `user_id` was known (nickname-only,
    pre-rename or pre-this-feature) are outside a `!기억삭제`'s reach — that is
    the intended, conservative trade-off; callers should tell the user their
    old-nickname memories may still be around (see `handle_memory_command`).
    Without a `user_id` (legacy bridge/playground path) there is no other
    identifier, so this stays identical to the old sender-only delete.
    """
    room = {"room_id": str(room_id)}
    if user_id is None:
        return {"$and": [room, {"sender": sender}]}
    return {"$and": [room, {"user_key": str(user_id)}]}
