"""Per-room feature switches and a helper to post a message to a room later.

Features are opt-in per room (`!메이플알림 켜기`, `!약속감지 켜기` ...) so that
nothing starts talking in a room that did not ask for it.
"""

from __future__ import annotations

from datetime import datetime

from app.boss.db import get_conn, init_schema
from app.boss.utils.week import now_kst

MAPLE_NOTICE = "maple_notice"          # important notices only
MAPLE_NOTICE_ALL = "maple_notice_all"  # every notice
MAPLE_EVENT = "maple_event"
PLAN_DETECT = "plan_detect"


def set_feature(room_id: int, feature: str, enabled: bool) -> None:
    init_schema()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO room_feature (room_id, feature, enabled, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(room_id, feature) DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at
            """,
            (room_id, feature, 1 if enabled else 0, now_kst().isoformat()),
        )


def is_enabled(room_id: int, feature: str) -> bool:
    init_schema()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT enabled FROM room_feature WHERE room_id=? AND feature=?", (room_id, feature)
        ).fetchone()
    return bool(row and row["enabled"])


def rooms_with(feature: str) -> list[int]:
    init_schema()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT room_id FROM room_feature WHERE feature=? AND enabled=1", (feature,)
        ).fetchall()
    return [int(r["room_id"]) for r in rows]


def post_to_room(room_id: int, message: str, dedup_key: str | None = None, when: datetime | None = None,
                 image_url: str | None = None) -> bool:
    """Queue a message for the Kakao bridge. Returns False if `dedup_key` was already queued.
    `image_url` is downloaded and sent right after the text (Iris sender only)."""
    now = now_kst()
    init_schema()
    with get_conn() as conn:
        if dedup_key and conn.execute("SELECT 1 FROM bot_outbox WHERE dedup_key=?", (dedup_key,)).fetchone():
            return False
        room = conn.execute("SELECT room_name FROM chat_room WHERE room_id=?", (room_id,)).fetchone()
        conn.execute(
            """
            INSERT INTO bot_outbox (room_id, room_name, message, status, scheduled_at, created_at, updated_at,
                                    dedup_key, image_url)
            VALUES (?, ?, ?, 'PENDING', ?, ?, ?, ?, ?)
            """,
            (room_id, room["room_name"] if room else str(room_id), message,
             (when or now).isoformat(), now.isoformat(), now.isoformat(), dedup_key, image_url),
        )
    return True
