"""Notice plans in group chat and offer a reminder.

"토요일 7시 강남에서 보자" -> the bot asks once whether to set a reminder. Replying
"응" to that message (KakaoTalk 답장) registers it without going through the LLM.

Only rooms that ran `!약속감지 켜기` are watched. A cheap regex picks candidate
messages (a date/time word plus a meeting verb) before the light model is asked.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta

from langchain_core.messages import HumanMessage, SystemMessage

from app.boss.utils.week import KST, now_kst
from app.dependencies import boss_repo, light_llm, logger
from app.services.room_features import PLAN_DETECT, is_enabled

_TIME_RE = re.compile(
    r"(오늘|내일|모레|글피|이번\s*주|다음\s*주|주말|[월화수목금토일]요일|\d{1,2}\s*월\s*\d{1,2}\s*일|"
    r"\d{1,2}\s*시|\d{1,2}:\d{2}|저녁|점심|아침|밤)"
)
_PLAN_RE = re.compile(r"(보자|봐요|볼까|만나|모이|모여|가자|갈까|약속|예약|출발|회식|모임|미팅|회의|집합|ㄱㄱ|"
                      r"먹자|먹을까|마시자|한잔|밥\s*먹|술\s*마|하자|할까|송년회|신년회|생일|파티|번개)")
_SOCIAL_RE = re.compile(r"(보자|만나|먹|마시|한잔|술|회식|모임|송년회|신년회|파티|번개|놀)")
_MEAL_HOURS = (("점심", 12), ("저녁", 18), ("아침", 8), ("밤", 20))
_AFFIRMATIVE_RE = re.compile(r"^(응|ㅇㅇ|ㅇ|네|넵|예|웅|좋아|좋아요|ㄱㄱ|고고|ok|okay|오케이|콜|부탁해?|등록해?(줘)?|해줘|ㅇㅋ)\b",
                             re.IGNORECASE)
_MARKER_RE = re.compile(r"\[약속 알림 #(\d+)\]")

MAX_SUGGESTIONS_PER_HOUR = 3
_recent: dict[int, list[float]] = {}

_SYSTEM = (
    "너는 단톡방 메시지에서 '정해진 약속'을 찾는다.\n"
    "메시지가 여러 사람이 특정 날짜/시각에 만나거나 무언가를 하기로 정한(또는 제안한) 약속이면 is_plan=true.\n"
    "단순 과거 이야기, 막연한 희망('언젠가 보자'), 질문만 있는 경우는 false.\n"
    "날짜는 계산하지 말고 메시지에 나온 표현 그대로 옮겨라 (예: '토요일 저녁 7시', '내일 점심 12시', '12월 5일').\n"
    "JSON 한 줄로만 답해라: "
    '{"is_plan": true/false, "title": "약속 내용 짧게(장소 포함)", "when": "날짜·시각 표현", "confidence": 0~1}'
)


def is_candidate(text: str) -> bool:
    return bool(text) and len(text) <= 300 and bool(_TIME_RE.search(text)) and bool(_PLAN_RE.search(text))


def is_affirmative(text: str) -> bool:
    return bool(_AFFIRMATIVE_RE.match((text or "").strip()))


def parse_plan(raw: str, now: datetime) -> dict | None:
    """Model reply -> {"title", "when", "has_time"} for a future plan, else None.
    The date expression is resolved here, not by the model (models miscount weekdays)."""
    from app.tools.reminder import _base_day, _parse_when

    match = re.search(r"\{.*\}", raw or "", re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    if not data.get("is_plan") or float(data.get("confidence") or 0) < 0.6:
        return None
    expr = str(data.get("when") or "").strip()
    if not expr:
        return None
    title = str(data.get("title") or "약속").strip()[:60]
    hour = re.search(r"(\d{1,2})\s*시|(\d{1,2}):\d{2}", expr)
    if hour and not re.search(r"오전|오후|아침|저녁|밤|새벽|점심", expr) and 7 <= int(hour.group(1) or hour.group(2)) <= 11 \
            and _SOCIAL_RE.search(f"{title} {expr}"):
        expr = f"저녁 {expr}"  # "토요일 7시에 보자" is 7pm
    when = _parse_when(expr)
    has_time = when is not None
    if when is None:
        base = _base_day(expr, now)
        if base.date() == now.date() and not re.search(r"오늘", expr):
            return None  # no date we could resolve
        default_hour = next((h for word, h in _MEAL_HOURS if word in expr), 9)
        when = base.replace(hour=default_hour, minute=0, second=0, microsecond=0)
        has_time = default_hour != 9
    if when <= now or when > now + timedelta(days=60):
        return None
    return {"title": title, "when": when, "has_time": has_time}


def remind_at(when: datetime, has_time: bool, now: datetime) -> datetime:
    if not has_time:
        return when  # 09:00 on that day
    for lead in (timedelta(hours=1), timedelta(minutes=30), timedelta(minutes=10)):
        if when - lead > now + timedelta(minutes=5):
            return when - lead
    return when


def _allow(room_id: int) -> bool:
    now = time.monotonic()
    recent = [t for t in _recent.get(room_id, []) if now - t < 3600]
    _recent[room_id] = recent
    return len(recent) < MAX_SUGGESTIONS_PER_HOUR


def _save_pending(room_id: int, plan: dict, at: datetime) -> int:
    seq = int(boss_repo.get_scheduler_state(f"plan:seq:{room_id}") or 0) + 1
    now = now_kst().isoformat()
    boss_repo.set_scheduler_state(f"plan:seq:{room_id}", str(seq), now)
    boss_repo.set_scheduler_state(
        f"plan:{room_id}:{seq}",
        json.dumps({"title": plan["title"], "when": plan["when"].isoformat(), "remind_at": at.isoformat()},
                   ensure_ascii=False),
        now,
    )
    return seq


async def maybe_suggest(room_id: int, sender: str, text: str) -> str | None:
    """Suggestion text to post for a plan-like message, or None."""
    if not is_candidate(text) or not is_enabled(room_id, PLAN_DETECT) or not _allow(room_id):
        return None
    now = now_kst()
    try:
        resp = await light_llm.ainvoke([
            SystemMessage(content=_SYSTEM),
            HumanMessage(content=f"[{sender}] {text}"),
        ])
    except Exception as e:
        logger.warning("plan detect failed: %s", e)
        return None
    plan = parse_plan(resp.content if isinstance(resp.content, str) else str(resp.content), now)
    if not plan:
        return None
    dedup = f"plan:dedup:{room_id}:{plan['when']:%Y%m%d%H%M}"
    if boss_repo.get_scheduler_state(dedup):
        return None
    boss_repo.set_scheduler_state(dedup, "1", now.isoformat())
    _recent.setdefault(room_id, []).append(time.monotonic())
    at = remind_at(plan["when"], plan["has_time"], now)
    seq = _save_pending(room_id, plan, at)
    when_text = f"{plan['when']:%m/%d(%a) %H:%M}" if plan["has_time"] else f"{plan['when']:%m/%d(%a)}"
    when_text = when_text.replace("Mon", "월").replace("Tue", "화").replace("Wed", "수").replace(
        "Thu", "목").replace("Fri", "금").replace("Sat", "토").replace("Sun", "일")
    return (f"[약속 알림 #{seq}] {when_text} {plan['title']}\n"
            f"{at:%m/%d %H:%M}에 알려드릴까요? 이 메시지에 '응'이라고 답장하면 등록할게요.")


def accept(room_id: int, quoted_text: str | None, reply: str) -> str | None:
    """If `reply` says yes to one of our suggestions, register the reminder."""
    if not quoted_text or not is_affirmative(reply):
        return None
    match = _MARKER_RE.search(quoted_text)
    if not match:
        return None
    seq = int(match.group(1))
    raw = boss_repo.get_scheduler_state(f"plan:{room_id}:{seq}")
    if not raw:
        return None
    if raw == "done":
        return "이미 등록한 약속 알림이에요."
    data = json.loads(raw)
    at = datetime.fromisoformat(data["remind_at"])
    if at <= now_kst():
        return "알림 시각이 이미 지났어요."
    from app.tools.reminder import enqueue_reminder

    when = datetime.fromisoformat(data["when"])
    reminder_id = enqueue_reminder(room_id, f"[약속 알림] {when:%H:%M} {data['title']}", at)
    boss_repo.set_scheduler_state(f"plan:{room_id}:{seq}", "done", now_kst().isoformat())
    return f"등록했어요. {at:%m/%d %H:%M}에 알려드릴게요. (리마인더 #{reminder_id})"


PLAN_COMMANDS = {"!약속감지"}


def handle_plan_command(room_id: int, name: str, args: list[str]) -> str | None:
    if name != "!약속감지":
        return None
    from app.services.room_features import set_feature

    arg = args[0] if args else ""
    if arg in ("켜기", "켜", "on"):
        set_feature(room_id, PLAN_DETECT, True)
        return ("약속 감지를 켰어요. 대화에서 약속이 정해지면 리마인더를 걸지 한 번 물어볼게요 "
                f"(한 시간에 최대 {MAX_SUGGESTIONS_PER_HOUR}번).")
    if arg in ("끄기", "꺼", "off"):
        set_feature(room_id, PLAN_DETECT, False)
        return "약속 감지를 껐어요."
    state = "켜짐" if is_enabled(room_id, PLAN_DETECT) else "꺼짐"
    return f"약속 감지: {state}\n사용법: !약속감지 켜기 / !약속감지 끄기"
