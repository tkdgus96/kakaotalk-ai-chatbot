"""User-facing memory management: view / delete / opt-out of stored facts.

Exposes the existing user_profile store through `!기억` commands and adds a
per-user opt-out so the store node stops extracting facts for users who don't
want to be remembered.

Identity: everything here prefers the stable Iris `user_id` when the caller has
one, and falls back to the `sender` nickname otherwise (legacy `POST /chat`
bridge, old rows). Nicknames in this room change daily, so keying only on them
made `!기억` show nothing and an opt-out silently expire on rename.
"""

from __future__ import annotations

from app.boss.db import get_conn
from app.boss.utils.week import now_kst
from app.config import settings
from app.dependencies import logger, user_profile_store
from app.user_identity import fact_where, fact_where_for_delete

MEMORY_COMMANDS = {"!기억", "!기억삭제", "!기억끄기", "!기억켜기", "!기억도움"}


def _ensure_optout_table() -> None:
    with get_conn() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS memory_optout ("
            "room_id INTEGER NOT NULL, sender TEXT NOT NULL, created_at TEXT NOT NULL, "
            "user_id INTEGER, "
            "PRIMARY KEY (room_id, sender))"
        )
        # Pre-existing DBs: nullable add-on, no-op error once it's there.
        try:
            conn.execute("ALTER TABLE memory_optout ADD COLUMN user_id INTEGER")
        except Exception:
            pass


def is_opted_out(room_id: int, sender: str, user_id: int | None = None) -> bool:
    """True if this person asked not to be remembered. Matches on user_id OR
    nickname: an opt-out must survive a rename, and rows written before user_id
    existed only have the nickname."""
    try:
        _ensure_optout_table()
        with get_conn() as conn:
            if user_id is not None:
                row = conn.execute(
                    "SELECT 1 FROM memory_optout WHERE room_id=? AND (user_id=? OR sender=?)",
                    (room_id, user_id, sender),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM memory_optout WHERE room_id=? AND sender=?", (room_id, sender)
                ).fetchone()
        return row is not None
    except Exception:
        return False


def set_optout(room_id: int, sender: str, opted_out: bool, user_id: int | None = None) -> None:
    _ensure_optout_table()
    with get_conn() as conn:
        if opted_out:
            conn.execute(
                "INSERT OR IGNORE INTO memory_optout (room_id, sender, created_at, user_id) "
                "VALUES (?,?,?,?)",
                (room_id, sender, now_kst().isoformat(), user_id),
            )
        elif user_id is not None:
            # Clear rows for this person under any nickname, otherwise a stale
            # pre-rename row would keep them opted out forever.
            conn.execute(
                "DELETE FROM memory_optout WHERE room_id=? AND (user_id=? OR sender=?)",
                (room_id, user_id, sender),
            )
        else:
            conn.execute(
                "DELETE FROM memory_optout WHERE room_id=? AND sender=?", (room_id, sender)
            )


def _my_facts(room_id: int, sender: str, user_id: int | None = None) -> list[str]:
    try:
        res = user_profile_store._collection.get(
            where=fact_where(room_id, sender, user_id), limit=50
        )
        return res.get("documents", []) if isinstance(res, dict) else []
    except Exception as e:
        logger.warning("memory fetch failed: %s", e)
        return []


def _delete_my_facts(
    room_id: int, sender: str, keyword: str | None, user_id: int | None = None
) -> int:
    """Delete this user's facts. Uses `fact_where_for_delete` — never the
    nickname-OR'ing `fact_where` — so a shared/ambiguous nickname can never
    delete a stranger's facts; see that function's docstring for the trade-off
    (pre-`user_key` legacy facts survive `!기억삭제`)."""
    try:
        res = user_profile_store._collection.get(
            where=fact_where_for_delete(room_id, sender, user_id),
            limit=50,
            include=["documents"],
        )
        ids = res.get("ids", []) if isinstance(res, dict) else []
        contents = res.get("documents", []) if isinstance(res, dict) else []
        if keyword:
            ids = [i for i, c in zip(ids, contents) if keyword in c]
        if not ids:
            return 0
        user_profile_store._collection.delete(ids=ids)
        return len(ids)
    except Exception as e:
        logger.warning("memory delete failed: %s", e)
        return 0


def _legacy_facts_may_remain(room_id: int, sender: str, user_id: int | None) -> bool:
    """True if this user might still have nickname-only facts that
    `_delete_my_facts` deliberately didn't touch (see `fact_where_for_delete`).
    Best-effort UX hint for the `!기억삭제` reply only — never used to decide
    what gets deleted."""
    if user_id is None:
        return False
    try:
        res = user_profile_store._collection.get(
            where=fact_where(room_id, sender, user_id), limit=1
        )
        return bool(res.get("ids")) if isinstance(res, dict) else False
    except Exception:
        return False


def handle_memory_command(
    room_id: int, sender: str, name: str, args: list[str], user_id: int | None = None
) -> str | None:
    if name == "!기억도움":
        return (
            "[기억 명령]\n"
            "!기억 — 나에 대해 저장된 내용 보기\n"
            "!기억삭제 [키워드] — 해당 내용 삭제 (키워드 없으면 전부)\n"
            "!기억끄기 / !기억켜기 — 앞으로 나를 기억할지 여부"
        )
    if name == "!기억":
        facts = _my_facts(room_id, sender, user_id)
        opt = " (현재 기억 끔)" if is_opted_out(room_id, sender, user_id) else ""
        if not facts:
            return f"{sender}에 대해 저장된 기억이 없어.{opt}"
        return f"[{sender}에 대해 기억하는 것]{opt}\n" + "\n".join(f"- {f}" for f in facts)
    if name == "!기억삭제":
        keyword = " ".join(args).strip() or None
        n = _delete_my_facts(room_id, sender, keyword, user_id)
        # Deletion is user_key-only when we have a user_id (see
        # fact_where_for_delete), so nickname-only facts from before a rename
        # can survive it -- tell the user rather than let it look like a no-op.
        hint = (
            " (옛 닉네임으로 저장된 기억은 남아있을 수 있어 -- !기억 으로 확인해줘)"
            if _legacy_facts_may_remain(room_id, sender, user_id)
            else ""
        )
        if n == 0:
            return "삭제할 기억을 찾지 못했어." + hint
        return f"기억 {n}건 삭제했어" + (f" ('{keyword}' 포함)." if keyword else " (전체).") + hint
    if name == "!기억끄기":
        set_optout(room_id, sender, True, user_id)
        return "앞으로 너에 대한 새 기억은 저장하지 않을게. (!기억켜기 로 되돌릴 수 있어)"
    if name == "!기억켜기":
        set_optout(room_id, sender, False, user_id)
        return "다시 기억을 저장할게."
    return None
