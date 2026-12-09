import re
from datetime import datetime, timedelta

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.boss.db import get_conn, init_schema
from app.boss.utils.week import now_kst
from app.config import settings

_WEEKDAYS = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6}


def _config_room(config: RunnableConfig | None) -> int | None:
    room = (config or {}).get("configurable", {}).get("room_id")
    return int(room) if room is not None else None


def _base_day(raw: str, now: datetime) -> datetime:
    if "내일" in raw:
        return now + timedelta(days=1)
    if "모레" in raw:
        return now + timedelta(days=2)
    # "12월 11일" or "12/11" (the bot's own suggestions write dates this way).
    date = (re.search(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일", raw)
            or re.search(r"(?<![\d/])(\d{1,2})\s*/\s*(\d{1,2})(?![\d/])", raw))
    if date:
        month, day = int(date.group(1)), int(date.group(2))
        try:
            base = now.replace(month=month, day=day)
        except ValueError:
            return now
        return base if base.date() >= now.date() else base.replace(year=now.year + 1)
    weekday = re.search(r"(다음\s*주\s*)?([월화수목금토일])요일", raw)
    if weekday:
        target = _WEEKDAYS[weekday.group(2)]
        if weekday.group(1):  # "다음주 월요일" = that weekday of next calendar week
            return now + timedelta(days=7 - now.weekday() + target)
        return now + timedelta(days=(target - now.weekday()) % 7)
    return now


def _parse_when(text: str):
    """'내일 오후 3시', '토요일 19:00', '12월 5일 오전 10시 30분', '30분 뒤' -> KST datetime."""
    raw = (text or "").strip()
    now = now_kst()

    minutes = re.search(r"(\d+)\s*분\s*(뒤|후)", raw)
    if minutes:
        return now + timedelta(minutes=int(minutes.group(1)))
    hours = re.search(r"(\d+)\s*시간\s*(뒤|후)", raw)
    if hours:
        return now + timedelta(hours=int(hours.group(1)))

    base = _base_day(raw, now)
    match = re.search(r"(\d{1,2})\s*시(?:\s*(\d{1,2})\s*분|\s*반)?", raw) or re.search(r"(\d{1,2}):(\d{2})", raw)
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0) if match.lastindex and match.lastindex >= 2 else 0
    if "반" in match.group(0):
        minute = 30
    pm = re.search(r"오후|저녁|밤", raw)
    am = re.search(r"오전|아침|새벽", raw)
    if (pm or (not am and 1 <= hour <= 6)) and hour < 12:
        hour += 12  # "3시에 보자" without 오전/오후 means 3pm
    if "오전" not in raw and "점심" in raw and hour < 12 and hour <= 2:
        hour += 12
    if "오전" in raw and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    when = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if base.date() == now.date() and when <= now:
        # "3시에 알려줘" said at 4pm means the next 3 o'clock, not one in the past.
        ambiguous = hour < 12 and not re.search(r"오전|오후|아침|저녁|밤|새벽", raw)
        if ambiguous and when + timedelta(hours=12) > now:
            when += timedelta(hours=12)
        elif "오늘" not in raw:
            when += timedelta(days=1)
    return when


def enqueue_reminder(room_id: int, message: str, when: datetime) -> int:
    """Put a one-shot message into bot_outbox for `room_id` at `when` (KST). Returns its id."""
    now = now_kst().isoformat()
    init_schema()
    with get_conn() as conn:
        room = conn.execute("SELECT room_name FROM chat_room WHERE room_id=?", (room_id,)).fetchone()
        cur = conn.execute(
            """
            INSERT INTO bot_outbox
            (room_id, room_name, message, status, scheduled_at, created_at, updated_at)
            VALUES (?, ?, ?, 'PENDING', ?, ?, ?)
            """,
            (room_id, room["room_name"] if room else "reminder", message, when.isoformat(), now, now),
        )
        return int(cur.lastrowid)


@tool
async def create_reminder(
    message: str, when: str, config: RunnableConfig, room_id: int | None = None, room_name: str = "reminder"
) -> str:
    """일반 리마인더를 생성합니다. when은 '내일 오후 3시', '토요일 19:00', '12월 5일 10시 반',
    '30분 뒤' 같은 표현을 지원합니다. 리마인더는 지금 대화 중인 방으로 전송됩니다."""
    scheduled_at = _parse_when(when)
    if scheduled_at is None:
        return "리마인더 시간을 해석하지 못했습니다. 예: 내일 오후 3시, 토요일 19:00, 30분 뒤"
    if scheduled_at <= now_kst():
        return f"이미 지난 시간이에요 ({scheduled_at:%Y-%m-%d %H:%M}). 시간을 다시 알려주세요."
    target_room_id = room_id or _config_room(config) or settings.playground_room_id
    reminder_id = enqueue_reminder(target_room_id, message, scheduled_at)
    return f"리마인더 #{reminder_id}를 등록했습니다. 시간: {scheduled_at:%Y-%m-%d %H:%M KST}, 내용: {message}"


@tool
async def list_reminders(config: RunnableConfig, room_id: int | None = None, limit: int = 10) -> str:
    """이 방에서 대기 중인 일반/봇 리마인더 목록을 조회합니다."""
    target_room_id = room_id or _config_room(config) or settings.playground_room_id
    init_schema()
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, message, scheduled_at
            FROM bot_outbox
            WHERE room_id=? AND status='PENDING'
            ORDER BY scheduled_at ASC
            LIMIT ?
            """,
            (target_room_id, limit),
        ).fetchall()
    if not rows:
        return "대기 중인 리마인더가 없습니다."
    return "\n".join(f"- #{r['id']} {r['scheduled_at']}: {r['message']}" for r in rows)


@tool
async def cancel_reminder(reminder_id: int, config: RunnableConfig) -> str:
    """리마인더 ID로 이 방의 대기 중인 리마인더를 취소합니다."""
    now = now_kst().isoformat()
    room_id = _config_room(config)
    init_schema()
    with get_conn() as conn:
        if room_id is None:
            cur = conn.execute(
                "UPDATE bot_outbox SET status='FAILED', updated_at=? WHERE id=? AND status='PENDING'",
                (now, reminder_id),
            )
        else:
            cur = conn.execute(
                "UPDATE bot_outbox SET status='FAILED', updated_at=? WHERE id=? AND room_id=? AND status='PENDING'",
                (now, reminder_id, room_id),
            )
    if cur.rowcount == 0:
        return "취소할 대기 리마인더를 찾지 못했습니다."
    return f"리마인더 #{reminder_id}를 취소했습니다."
