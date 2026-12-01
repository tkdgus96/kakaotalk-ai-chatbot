"""MapleStory notices, event deadlines and the owner's weekly boss status.

- New notices / update notes / events are posted to rooms that turned on
  `!메이플알림` (checked every few minutes by the feature watcher).
- Events ending within a few days are listed once a day in the same rooms.
- `!내보스` lists the bot owner's characters with weekly bosses left. The
  scheduler API only answers for characters of the account that owns the API
  key, so this is an admin command and a weekly reminder to the owner's chat.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

from app.boss.utils.week import now_kst
from app.config import settings
from app.dependencies import boss_repo, logger
from app.services.room_features import MAPLE_EVENT, MAPLE_NOTICE, post_to_room, rooms_with, set_feature

# Nexon endpoint -> (list field, label)
NOTICE_KINDS = {
    "notice": ("notice", "공지"),
    "notice-update": ("update_notice", "업데이트"),
    "notice-event": ("event_notice", "이벤트"),
}
EVENT_ENDING_DAYS = 3
_SEEN_KEEP = 200


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _seen_key(endpoint: str) -> str:
    return f"maple_notice_seen:{endpoint}"


def new_notices(endpoint: str, items: list[dict]) -> list[dict]:
    """Items not seen before. On the very first run everything is marked seen and
    nothing is returned, so turning the feature on does not dump 20 old notices."""
    state = boss_repo.get_scheduler_state(_seen_key(endpoint))
    ids = [int(i["notice_id"]) for i in items if i.get("notice_id") is not None]
    now = now_kst().isoformat()
    if not state:
        boss_repo.set_scheduler_state(_seen_key(endpoint), json.dumps(ids[:_SEEN_KEEP]), now)
        return []
    try:
        seen = set(json.loads(state["value"] if hasattr(state, "keys") else state))
    except (ValueError, TypeError):
        seen = set()
    fresh = [i for i in items if i.get("notice_id") is not None and int(i["notice_id"]) not in seen]
    if fresh:
        keep = ids + [x for x in seen if x not in ids]
        boss_repo.set_scheduler_state(_seen_key(endpoint), json.dumps(keep[:_SEEN_KEEP]), now)
    return fresh


def format_notice(label: str, item: dict) -> str:
    line = f"[메이플 {label}] {item.get('title', '').strip()}"
    start, end = _parse_time(item.get("date_event_start")), _parse_time(item.get("date_event_end"))
    if start and end:
        line += f"\n기간: {start:%m/%d %H:%M} ~ {end:%m/%d %H:%M}"
    if item.get("url"):
        line += f"\n{item['url']}"
    return line


async def poll_notices() -> int:
    """Post new notices to subscribed rooms. Returns how many messages were queued."""
    from app.tools.maplestory import nexon_get

    rooms = rooms_with(MAPLE_NOTICE)
    if not rooms or not settings.nexon_api_key:
        return 0
    queued = 0
    for endpoint, (field, label) in NOTICE_KINDS.items():
        items = (await nexon_get(endpoint)).get(field) or []
        for item in reversed(new_notices(endpoint, items)):  # oldest first
            text = format_notice(label, item)
            for room_id in rooms:
                if post_to_room(room_id, text, dedup_key=f"maple:{endpoint}:{item['notice_id']}:{room_id}"):
                    queued += 1
    return queued


def ending_events(items: list[dict], now: datetime, days: int = EVENT_ENDING_DAYS) -> list[dict]:
    out = []
    for item in items:
        end = _parse_time(item.get("date_event_end"))
        if end and now <= end.replace(tzinfo=now.tzinfo or end.tzinfo) <= now + timedelta(days=days):
            out.append(item)
    return sorted(out, key=lambda i: i.get("date_event_end") or "")


def format_ending(items: list[dict], now: datetime) -> str:
    lines = [f"[메이플 이벤트 마감 임박] {EVENT_ENDING_DAYS}일 안에 끝나는 이벤트"]
    for item in items:
        end = _parse_time(item.get("date_event_end"))
        left = (end.date() - now.date()).days if end else None
        when = "오늘" if left == 0 else (f"{left}일 뒤" if left else "")
        lines.append(f"- {item.get('title', '').strip()} ({end:%m/%d %H:%M} 종료, {when})")
    return "\n".join(lines)


async def post_ending_events(now: datetime) -> int:
    from app.tools.maplestory import nexon_get

    rooms = rooms_with(MAPLE_EVENT)
    if not rooms or not settings.nexon_api_key:
        return 0
    items = ending_events((await nexon_get("notice-event")).get("event_notice") or [], now)
    if not items:
        return 0
    text = format_ending(items, now)
    day = now.date().isoformat()
    return sum(post_to_room(r, text, dedup_key=f"maple:ending:{day}:{r}") for r in rooms)


async def list_events_text() -> str:
    from app.tools.maplestory import nexon_get

    now = now_kst()
    items = (await nexon_get("notice-event")).get("event_notice") or []
    live = [i for i in items if (_parse_time(i.get("date_event_end")) or now) >= now]
    if not live:
        return "진행 중인 이벤트 정보를 가져오지 못했어요."
    lines = ["[진행 중인 메이플 이벤트]"]
    for item in sorted(live, key=lambda i: i.get("date_event_end") or ""):
        end = _parse_time(item.get("date_event_end"))
        lines.append(f"- {item.get('title', '').strip()}" + (f" (~{end:%m/%d})" if end else ""))
    return "\n".join(lines)


# ------------------------------------------------------------ owner's bosses

def remaining_bosses(state: dict) -> dict:
    """Weekly bosses registered in the scheduler but not cleared yet."""
    left = [
        f"{b.get('content_name')}({b.get('difficulty')})"
        for b in state.get("boss_contents") or []
        if b.get("cycle") == "bossWeekly" and b.get("registration_flag") == "true" and b.get("complete_flag") != "true"
    ]
    return {
        "name": state.get("character_name"),
        "level": state.get("character_level"),
        "cleared": int(state.get("weekly_boss_clear_count") or 0),
        "limit": int(state.get("weekly_boss_clear_limit_count") or 0),
        "left": left,
    }


async def my_boss_status(min_level: int = 200, api_key: str | None = None) -> str:
    """Weekly bosses left on the account of `api_key` (default: the bot's own key)."""
    from app.tools.maplestory import nexon_get

    accounts = (await nexon_get("character/list", api_key=api_key)).get("account_list") or []
    chars = [c for a in accounts for c in a.get("character_list") or [] if (c.get("character_level") or 0) >= min_level]
    if not chars:
        return "API 키 계정에서 조회할 캐릭터를 찾지 못했어요."
    sem = asyncio.Semaphore(5)

    async def one(c):
        async with sem:
            return await nexon_get("scheduler/character-state", api_key=api_key, ocid=c["ocid"])

    states = await asyncio.gather(*(one(c) for c in chars))
    rows = [remaining_bosses(s) for s in states if s.get("character_name")]
    todo = [r for r in rows if r["left"]]
    total_cleared = sum(r["cleared"] for r in rows)
    lines = [f"[이번 주 보스 현황] 캐릭터 {len(rows)}개, 이번 주 클리어 {total_cleared}회"]
    if not todo:
        lines.append("스케줄러에 등록한 주간 보스를 모두 잡았어요.")
    for r in sorted(todo, key=lambda r: -(r["level"] or 0)):
        lines.append(f"- {r['name']} (Lv.{r['level']}, {r['cleared']}/{r['limit']}): {', '.join(r['left'])}")
    lines.append("(스케줄러에 등록한 보스 기준, 넥슨 데이터는 보스 완료 시점에 갱신)")
    return "\n".join(lines)


async def remind_my_bosses(now: datetime) -> bool:
    """Wednesday evening, before the Thursday reset: send the owner what is left."""
    chat = settings.report_chat_id
    if not chat or not settings.nexon_api_key:
        return False
    key = f"maple:my-bosses:{now.date().isoformat()}"
    if boss_repo.outbox_dedup_exists(key):
        return False
    text = await my_boss_status()
    return post_to_room(chat, "목요일 초기화 전 알림\n" + text, dedup_key=key)


# ------------------------------------------------------------------ commands

MAPLE_COMMANDS = {"!메이플알림", "!내보스", "!메이플이벤트"}  # !내보스 [키삭제|등록]


async def handle_maple_command(room_id: int, sender: str, name: str, args: list[str],
                               sender_id: int | None = None) -> str | None:
    if name == "!메이플알림":
        arg = args[0] if args else ""
        if arg in ("켜기", "켜", "on"):
            set_feature(room_id, MAPLE_NOTICE, True)
            set_feature(room_id, MAPLE_EVENT, True)
            return "이 방에 메이플 공지·업데이트·이벤트 알림과 이벤트 마감 알림(매일 10시)을 보낼게요."
        if arg in ("끄기", "꺼", "off"):
            set_feature(room_id, MAPLE_NOTICE, False)
            set_feature(room_id, MAPLE_EVENT, False)
            return "메이플 알림을 껐어요."
        return "사용법: !메이플알림 켜기 / !메이플알림 끄기\n새 공지·업데이트·이벤트와 마감 임박 이벤트를 알려줘요."
    if name == "!메이플이벤트":
        return await list_events_text()
    if name == "!내보스":
        return await _my_bosses_command(room_id, sender, sender_id, args)
    return None


async def _my_bosses_command(room_id: int, sender: str, sender_id: int | None, args: list[str]) -> str:
    from app.services import maple_keys
    from app.services.report_service import is_admin

    ukey = maple_keys.user_key(room_id, sender, sender_id)
    if args and args[0] in ("키삭제", "삭제"):
        if maple_keys.delete_key(ukey):
            return "등록한 넥슨 API 키를 지웠어요. 넥슨 사이트에서 애플리케이션을 삭제하면 키 자체도 폐기돼요."
        return "등록된 키가 없어요."
    personal = maple_keys.get_key(ukey)
    if personal:
        return await my_boss_status(api_key=personal)
    if args and args[0] in ("등록", "키등록"):
        pass  # fall through to the link even for admins
    elif is_admin(room_id, sender):
        return await my_boss_status()  # the bot's own key belongs to the admin
    if not maple_keys.enabled():
        return "개인 키 등록이 아직 설정되지 않았어요 (관리자: MAPLE_KEY_SECRET 필요)."
    if not maple_keys.https_ok():
        return "개인 키 등록 페이지는 https 주소가 설정된 뒤에 열 수 있어요 (관리자: PUBLIC_BASE_URL)."
    url = maple_keys.issue_link(ukey, sender, room_id)
    return (
        f"{sender}님, 보스 현황은 본인 넥슨 API 키로만 조회돼요. 아래 링크에서 키를 등록해 주세요 "
        f"({maple_keys.LINK_MINUTES}분 동안 한 번만 쓸 수 있어요).\n{url}\n"
        "키는 이 단톡방에 붙여넣지 말고 링크 페이지에만 넣어 주세요."
    )
