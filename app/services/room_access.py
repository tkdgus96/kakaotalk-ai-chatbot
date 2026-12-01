"""Let new group chats ask to use the bot; the admin approves each one.

Flow (linked from the website):
1. A visitor opens a 1:1 chat with the bot through its open-chat link
   (BOT_OPEN_CHAT_URL) and sends `!사용신청 [room name or open-chat link]`.
   The request is posted to the admin's report chat right away.
2. The admin answers `!방승인 N` (or `!방거절 N`). Approval sends a one-time code
   back to the chat the request came from; that chat itself is not approved.
3. Once the bot is in the target room (an open chat: the admin joins through
   the link; a normal group chat: someone who has the bot as a friend invites
   it), someone sends `!사용시작 CODE` there. That room is added to
   `settings.allowed_rooms` (stored in `approved_room`, reloaded at startup).

Rooms listed in ALLOWED_ROOMS stay allowed regardless of these tables.
"""

from __future__ import annotations

import secrets
import time
from datetime import datetime, timedelta

from app.boss.db import get_conn
from app.boss.utils.week import now_kst
from app.config import settings
from app.dependencies import logger
from app.services.room_features import post_to_room

MAX_PENDING = 5            # stop accepting requests while this many wait for a decision
CODE_DAYS = 7              # an approval code works once within this many days
HINT_EVERY = 24 * 3600     # remind an unapproved room about !사용신청 at most once a day
NOTE_MAX = 200
ACCESS_COMMANDS = {"!사용신청", "!사용시작", "!방승인", "!방거절", "!방해제", "!방목록"}

_last_hint: dict[int, float] = {}

WELCOME = (
    "온반봇을 이 방에서 쓸 수 있게 됐어요!\n"
    "메시지 앞에 !를 붙여서 말을 걸어 주세요. 예: !오늘 서울 날씨 어때?\n"
    "명령어는 !도움말, 전체 안내는 https://onbanbot.com/commands"
)


def _ensure_tables() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS access_request (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_room_id INTEGER NOT NULL,
                source_room_name TEXT,
                requester TEXT,
                note TEXT,
                status TEXT NOT NULL,          -- PENDING / APPROVED / REJECTED / USED
                code TEXT,
                code_expires_at TEXT,
                created_at TEXT NOT NULL,
                decided_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS approved_room (
                room_id INTEGER PRIMARY KEY,
                room_name TEXT,
                request_id INTEGER,
                approved_at TEXT NOT NULL,
                revoked_at TEXT
            )
            """
        )


def load_approved_rooms() -> int:
    """Add every approved room to settings.allowed_rooms. Returns how many."""
    _ensure_tables()
    with get_conn() as conn:
        rows = conn.execute("SELECT room_id FROM approved_room WHERE revoked_at IS NULL").fetchall()
    for r in rows:
        settings.allowed_rooms.add(int(r["room_id"]))
    return len(rows)


def _request(request_id: int):
    with get_conn() as conn:
        return conn.execute("SELECT * FROM access_request WHERE id=?", (request_id,)).fetchone()


# ------------------------------------------------------------------ visitors

def request_access(source_room_id: int, source_room_name: str, requester: str, note: str) -> str:
    _ensure_tables()
    now = now_kst()
    note = " ".join(note.split())[:NOTE_MAX]
    with get_conn() as conn:
        mine = conn.execute(
            "SELECT * FROM access_request WHERE source_room_id=? ORDER BY id DESC LIMIT 1", (source_room_id,)
        ).fetchone()
        if mine and mine["status"] == "PENDING":
            return f"이미 신청했어요 (#{mine['id']}). 관리자가 확인하면 여기로 알려드릴게요."
        if mine and mine["status"] == "REJECTED" and mine["decided_at"] and \
                now - datetime.fromisoformat(mine["decided_at"]) < timedelta(days=7):
            return "최근 신청이 거절됐어요. 일주일 뒤에 다시 신청해 주세요."
        pending = conn.execute("SELECT COUNT(*) AS n FROM access_request WHERE status='PENDING'").fetchone()["n"]
        if pending >= MAX_PENDING:
            return "지금은 신청이 밀려 있어요. 나중에 다시 신청해 주세요."
        request_id = conn.execute(
            "INSERT INTO access_request (source_room_id, source_room_name, requester, note, status, created_at) "
            "VALUES (?, ?, ?, ?, 'PENDING', ?)",
            (source_room_id, source_room_name, requester, note, now.isoformat()),
        ).lastrowid
    if settings.report_chat_id:
        post_to_room(
            settings.report_chat_id,
            f"[사용 신청 #{request_id}] {requester}\n"
            f"쓰고 싶은 방: {note or '(안 적음)'}\n"
            f"신청한 곳: {source_room_name} ({source_room_id})\n"
            f"승인: !방승인 {request_id} / 거절: !방거절 {request_id}",
        )
    logger.info("access requested #%s from %s (%s): %s", request_id, source_room_id, requester, note)
    tip = "" if note else "\n어느 방에서 쓸지 알려주시면 더 빨라요. 예: !사용신청 우리 길드방 (오픈채팅이면 링크)"
    return f"사용 신청을 보냈어요 (#{request_id}). 관리자가 확인하면 여기로 알려드릴게요.{tip}"


def _join_guide(note: str) -> str:
    if "open.kakao.com" in note:
        return "적어 주신 오픈채팅방에 관리자가 곧 온반봇을 들여보낼게요."
    kid = f" (카카오톡 ID: {settings.bot_kakao_id})" if settings.bot_kakao_id else ""
    return ("일반 단톡방은 카카오톡에서 친구만 초대할 수 있어서, 온반봇을 친구로 추가한 뒤 "
            f"단톡방에 초대해 주세요{kid}. 오픈채팅방이면 링크를 보내 주시면 관리자가 들여보낼게요.")


def start_room(room_id: int, room_name: str, code: str) -> str:
    """`!사용시작 CODE` in the room that should be approved."""
    _ensure_tables()
    if room_id in settings.allowed_rooms:
        return "이 방은 이미 온반봇을 쓸 수 있어요."
    now = now_kst()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM access_request WHERE code=? AND status='APPROVED'", (code.strip(),)
        ).fetchone()
        if not row or datetime.fromisoformat(row["code_expires_at"]) < now:
            return "코드가 맞지 않거나 기간이 지났어요. 승인 안내에 있던 코드를 다시 확인해 주세요."
        conn.execute("UPDATE access_request SET status='USED' WHERE id=?", (row["id"],))
        conn.execute(
            "INSERT INTO approved_room (room_id, room_name, request_id, approved_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(room_id) DO UPDATE SET room_name=excluded.room_name, request_id=excluded.request_id, "
            "approved_at=excluded.approved_at, revoked_at=NULL",
            (room_id, room_name, row["id"], now.isoformat()),
        )
    settings.allowed_rooms.add(room_id)
    if settings.report_chat_id:
        post_to_room(settings.report_chat_id, f"[사용 시작 #{row['id']}] {room_name} ({room_id}) 방에서 쓰기 시작했어요.")
    return WELCOME


# --------------------------------------------------------------------- admin

def decide(request_id: int, approve: bool) -> str:
    _ensure_tables()
    row = _request(request_id)
    if not row:
        return f"#{request_id} 신청을 찾지 못했어요."
    if row["status"] != "PENDING":
        return f"#{request_id}는 이미 처리됐어요 ({row['status']})."
    now = now_kst()
    source = int(row["source_room_id"])
    if not approve:
        with get_conn() as conn:
            conn.execute("UPDATE access_request SET status='REJECTED', decided_at=? WHERE id=?",
                         (now.isoformat(), request_id))
        post_to_room(source, "죄송해요, 이번 사용 신청은 승인되지 않았어요.")
        return f"#{request_id} 신청을 거절했어요."
    code = f"{secrets.randbelow(10**6):06d}"
    with get_conn() as conn:
        conn.execute(
            "UPDATE access_request SET status='APPROVED', code=?, code_expires_at=?, decided_at=? WHERE id=?",
            (code, (now + timedelta(days=CODE_DAYS)).isoformat(), now.isoformat(), request_id),
        )
    post_to_room(
        source,
        f"사용 신청이 승인됐어요!\n{_join_guide(row['note'] or '')}\n"
        f"온반봇이 방에 들어가면 그 방에서 아래처럼 보내 주세요. ({CODE_DAYS}일 안에 한 번 쓸 수 있어요)\n"
        f"!사용시작 {code}",
    )
    return f"#{request_id} 승인했어요. 신청한 곳으로 코드 {code}를 보냈어요.\n쓰고 싶은 방: {row['note'] or '(안 적음)'}"


def revoke(room_id: int) -> str:
    _ensure_tables()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM approved_room WHERE room_id=? AND revoked_at IS NULL", (room_id,)).fetchone()
        if not row:
            return f"{room_id}는 신청으로 승인된 방이 아니에요. (ALLOWED_ROOMS에 있는 방은 여기서 해제되지 않아요)"
        conn.execute("UPDATE approved_room SET revoked_at=? WHERE room_id=?", (now_kst().isoformat(), room_id))
    settings.allowed_rooms.discard(room_id)
    return f"{row['room_name']} ({room_id}) 방의 사용을 해제했어요."


def list_requests() -> str:
    _ensure_tables()
    with get_conn() as conn:
        pending = conn.execute(
            "SELECT * FROM access_request WHERE status IN ('PENDING','APPROVED') ORDER BY id").fetchall()
        rooms = conn.execute("SELECT * FROM approved_room WHERE revoked_at IS NULL ORDER BY approved_at").fetchall()
    if not pending and not rooms:
        return "신청이나 승인된 방이 없어요."
    lines = []
    if pending:
        lines.append("[신청]")
        label = {"PENDING": "대기", "APPROVED": "코드 발급, 사용 전"}
        lines += [f"#{r['id']} {label[r['status']]} {r['requester']}: {r['note'] or '(방 안 적음)'}" for r in pending]
    if rooms:
        lines.append("[승인된 방] (해제: !방해제 방ID)")
        lines += [f"{r['room_name']} ({r['room_id']})" for r in rooms]
    return "\n".join(lines)


def unapproved_hint(room_id: int) -> str:
    """Answer for a !command in a room that is not allowed: a short hint once a day, else nothing."""
    now = time.monotonic()
    if now - _last_hint.get(room_id, -HINT_EVERY) < HINT_EVERY:
        return ""
    _last_hint[room_id] = now
    return ("이 방은 아직 온반봇 사용 승인 전이에요.\n"
            "!사용신청 [쓰고 싶은 방] 으로 신청하거나, 승인 코드를 받았다면 !사용시작 [코드] 를 보내 주세요.")


def handle_access_command(room_id: int, room_name: str, sender: str, name: str, args: list[str]) -> str | None:
    if name not in ACCESS_COMMANDS:
        return None
    if name == "!사용신청":
        return request_access(room_id, room_name or str(room_id), sender, " ".join(args))
    if name == "!사용시작":
        if not args:
            return "사용법: !사용시작 [승인 코드]"
        return start_room(room_id, room_name or str(room_id), args[0])
    from app.services.report_service import is_admin

    if not is_admin(room_id, sender):
        return "관리자만 쓸 수 있는 명령이에요."
    if name == "!방목록":
        return list_requests()
    arg = args[0].lstrip("#") if args else ""
    if not arg.lstrip("-").isdigit():
        what = "방ID" if name == "!방해제" else "신청 번호"
        return f"사용법: {name} [{what}]  (!방목록에서 확인)"
    if name == "!방해제":
        return revoke(int(arg))
    return decide(int(arg), approve=(name == "!방승인"))
