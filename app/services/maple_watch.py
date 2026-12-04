"""MapleStory notices, event deadlines and the owner's weekly boss status.

- Important notices go to rooms that turned on `!메이플알림`: update notes
  (with a short summary of the patch notes), Sunday Maple, game maintenance
  (client patch, emergency or extended maintenance) and showcases. Rooms that
  chose `!메이플알림 전체` get every notice. Checked every 10 minutes.
  Sunday Maple is a poster image, so its first image is sent after the text.
- Events ending within a few days are listed once a day in the same rooms.
- `!내보스` lists the bot owner's characters with weekly bosses left. The
  scheduler API only answers for characters of the account that owns the API
  key, so this is an admin command and a weekly reminder to the owner's chat.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from datetime import datetime, timedelta

from app.boss.utils.week import now_kst
from app.config import settings
from app.dependencies import boss_repo, logger
from app.services.room_features import (
    MAPLE_EVENT,
    MAPLE_NOTICE,
    MAPLE_NOTICE_ALL,
    is_enabled,
    post_to_room,
    rooms_with,
    set_feature,
)

# Nexon endpoint -> (list field, label)
NOTICE_KINDS = {
    "notice": ("notice", "공지"),
    "notice-update": ("update_notice", "업데이트"),
    "notice-event": ("event_notice", "이벤트"),
}
EVENT_ENDING_DAYS = 3
# Titles worth a ping in every subscribed room. Update notes are always important.
_IMPORTANT = {
    "notice": re.compile(r"클라이언트 패치|전체 월드|임시\s*점검|긴급\s*점검|연장|쇼케이스|라이브"),
    "notice-event": re.compile(r"썬데이\s*메이플|쇼케이스|라이브"),
}
_FINISHED = re.compile(r"\[(점검|패치)완료\]|\(완료\)|\[종료\]")
_MINOR_UPDATE = re.compile(r"\d\(\d+\)\s*업데이트")  # "1.2.419(5) 업데이트": small follow-up patch
_PATCH_SYS = (
    "너는 메이플스토리 업데이트 안내를 단톡방용으로 요약한다. 아래는 넥슨 공식 업데이트 안내의 목차와 본문 앞부분이다. "
    "유저가 관심 가질 핵심(신규 컨텐츠, 이벤트, 직업·스킬 조정, 보상, 편의 개선)을 3~6개 불릿으로, "
    "불릿마다 한 줄, '- '로 시작해 써라. 원문에 없는 내용은 쓰지 마라. 마크다운 볼드나 헤더는 쓰지 마라."
)
_SEEN_KEEP = 200
# Notices whose content is a poster: the first image of the post is sent to the room.
_IMAGE_NOTICE = re.compile(r"썬데이\s*메이플")
_DETAIL = {"notice": "notice/detail", "notice-update": "notice-update/detail", "notice-event": "notice-event/detail"}
_IMG_SRC = re.compile(r"""<img[^>]+src=["'](https?://[^"']+)["']""", re.I)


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


def is_important(endpoint: str, item: dict) -> bool:
    title = item.get("title") or ""
    if _FINISHED.search(title):
        return False
    if endpoint == "notice-update":
        return True
    pattern = _IMPORTANT.get(endpoint)
    return bool(pattern and pattern.search(title))


def _patch_text(contents: str, limit: int = 8000) -> str:
    """Table of contents first (it lists every section), then the opening text."""
    toc = re.search(r'se-table-of-contents.*?</ul>', contents, re.S)
    toc_text = re.sub(r"<[^>]+>", "\n", toc.group(0)) if toc else ""
    body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", contents, flags=re.S)
    body = re.sub(r"<[^>]+>", "\n", body)
    clean = lambda t: re.sub(r"\n\s*\n+", "\n", html.unescape(t)).strip()
    return (f"[목차]\n{clean(toc_text)}\n\n[본문]\n" if toc_text else "") + clean(body)[:limit]


async def summarize_update(item: dict) -> str | None:
    """A few bullets from a big update note. None for small follow-up patches or on any failure."""
    if _MINOR_UPDATE.search(item.get("title") or ""):
        return None
    try:
        from langchain_core.messages import HumanMessage, SystemMessage

        from app.dependencies import fact_extractor_llm
        from app.tools.maplestory import nexon_get

        detail = await nexon_get("notice-update/detail", notice_id=item["notice_id"])
        text = _patch_text(detail.get("contents") or "")
        if len(text) < 200:
            return None
        resp = await fact_extractor_llm.ainvoke([SystemMessage(content=_PATCH_SYS), HumanMessage(content=text)])
        try:
            from app.services.usage_service import record_message_usage

            record_message_usage(resp, "maple_patch", settings.light_model, 0)
        except Exception:
            pass
        out = resp.content if isinstance(resp.content, str) else str(resp.content)
        lines = [ln.strip() for ln in out.splitlines() if ln.strip().startswith(("-", "•"))]
        return "\n".join(lines[:6]) or None
    except Exception as e:
        logger.warning("update summary failed for %s: %s", item.get("notice_id"), e)
        return None


def first_image(contents: str) -> str | None:
    m = _IMG_SRC.search(contents or "")
    return html.unescape(m.group(1)) if m else None


async def notice_image(endpoint: str, item: dict) -> str | None:
    """Poster image URL for notices like Sunday Maple. None for other notices or on any failure."""
    if not _IMAGE_NOTICE.search(item.get("title") or ""):
        return None
    try:
        from app.tools.maplestory import nexon_get

        detail = await nexon_get(_DETAIL[endpoint], notice_id=item["notice_id"])
        return first_image(detail.get("contents") or "")
    except Exception as e:
        logger.warning("notice image failed for %s: %s", item.get("notice_id"), e)
        return None


def format_notice(label: str, item: dict, summary: str | None = None) -> str:
    line = f"[메이플 {label}] {item.get('title', '').strip()}"
    start, end = _parse_time(item.get("date_event_start")), _parse_time(item.get("date_event_end"))
    if start and end:
        line += f"\n기간: {start:%m/%d %H:%M} ~ {end:%m/%d %H:%M}"
    if summary:
        line += f"\n{summary}"
    if item.get("url"):
        line += f"\n{item['url']}"
    return line


async def poll_notices() -> int:
    """Post new notices to subscribed rooms. Returns how many messages were queued."""
    from app.tools.maplestory import nexon_get

    rooms = rooms_with(MAPLE_NOTICE)
    everything = set(rooms_with(MAPLE_NOTICE_ALL))
    if not rooms or not settings.nexon_api_key:
        return 0
    queued = 0
    for endpoint, (field, label) in NOTICE_KINDS.items():
        items = (await nexon_get(endpoint)).get(field) or []
        for item in reversed(new_notices(endpoint, items)):  # oldest first
            important = is_important(endpoint, item)
            targets = rooms if important else [r for r in rooms if r in everything]
            if not targets:
                continue
            summary = await summarize_update(item) if endpoint == "notice-update" else None
            text = format_notice(label, item, summary)
            image = await notice_image(endpoint, item)
            for room_id in targets:
                if post_to_room(room_id, text, dedup_key=f"maple:{endpoint}:{item['notice_id']}:{room_id}",
                                image_url=image):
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

_DIFFICULTY = {"easy": "이지", "normal": "노멀", "hard": "하드", "chaos": "카오스", "extreme": "익스트림"}


def _boss_label(name: str, diffs: list[str]) -> str:
    return f"{name}({'/'.join(_DIFFICULTY.get(d.lower(), d) for d in diffs)})"


def remaining_bosses(state: dict) -> dict:
    """Weekly bosses cleared and still to do for one character.

    Nexon marks a cleared boss with complete_flag, even at a difficulty that was
    not registered in the scheduler. A boss can be cleared at one difficulty a
    week, so a registered difficulty of a boss already cleared at another one is
    not "left" (cleared Hard Kaling, registered Normal Kaling)."""
    weekly = sorted(
        (b for b in state.get("boss_contents") or [] if b.get("cycle") == "bossWeekly"),
        key=lambda b: b.get("list_order_no") or 0,
    )
    done: dict[str, list[str]] = {}
    for b in weekly:
        if b.get("complete_flag") == "true":
            done.setdefault(b.get("content_name") or "", []).append(b.get("difficulty") or "")
    left: dict[str, list[str]] = {}
    for b in weekly:
        name = b.get("content_name") or ""
        if b.get("registration_flag") == "true" and b.get("complete_flag") != "true" and name not in done:
            left.setdefault(name, []).append(b.get("difficulty") or "")
    return {
        "name": state.get("character_name"),
        "level": state.get("character_level"),
        "cleared": int(state.get("weekly_boss_clear_count") or 0),
        "limit": int(state.get("weekly_boss_clear_limit_count") or 0),
        "done": [_boss_label(n, d) for n, d in done.items()],
        "left": [_boss_label(n, d) for n, d in left.items()],
    }


def _next_reset(now: datetime) -> datetime:
    """Weekly bosses reset on Thursday 00:00 KST."""
    days = (3 - now.weekday()) % 7 or 7
    return (now + timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)


def format_boss_status(rows: list[dict], now: datetime) -> str:
    shown = sorted((r for r in rows if r["done"] or r["left"] or r["cleared"]), key=lambda r: -(r["level"] or 0))
    reset = _next_reset(now)
    total = sum(r["cleared"] for r in rows)
    lines = [f"[이번 주 보스] 클리어 {total}회 · {reset:%m/%d}(목) 0시 초기화"]
    if not shown:
        lines.append("스케줄러에 등록한 주간 보스가 없어요.")
    for r in shown:
        rest = max(r["limit"] - r["cleared"], 0)
        state = f"{rest}회 남음" if rest else "이번 주 끝"
        lines.append("")
        lines.append(f"▸ {r['name']} Lv.{r['level']} · {r['cleared']}/{r['limit']}회 ({state})")
        if r["done"]:
            lines.append(f"  잡음: {', '.join(r['done'])}")
        if r["left"] and rest:
            more = f" (이 중 {rest}개까지 결정석 판매 가능)" if len(r["left"]) > rest else ""
            lines.append(f"  남음: {', '.join(r['left'])}{more}")
        elif not r["left"] and rest:
            lines.append("  남음: 스케줄러에 등록한 보스는 다 잡았어요")
    hidden = len(rows) - len(shown)
    lines.append("")
    if hidden:
        lines.append(f"보스를 등록하지 않은 캐릭터 {hidden}개는 뺐어요.")
    lines.append("넥슨 스케줄러 기준이고, 보스를 잡은 직후에는 반영이 늦을 수 있어요.")
    return "\n".join(lines)


async def my_boss_status(min_level: int = 200, api_key: str | None = None) -> str:
    """Weekly bosses of the account that owns `api_key` (default: the bot's own key)."""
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
    return format_boss_status(rows, now_kst())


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
        if arg in ("켜기", "켜", "on", "중요"):
            set_feature(room_id, MAPLE_NOTICE, True)
            set_feature(room_id, MAPLE_NOTICE_ALL, False)
            set_feature(room_id, MAPLE_EVENT, True)
            return ("이 방에 메이플 중요 공지를 보낼게요: 업데이트 안내(요약 포함), 썬데이 메이플, "
                    "클라이언트 패치·임시 점검, 쇼케이스. 매일 10시엔 마감 임박 이벤트도 알려줘요.\n"
                    "모든 공지를 받으려면 !메이플알림 전체")
        if arg in ("전체", "모두", "all"):
            set_feature(room_id, MAPLE_NOTICE, True)
            set_feature(room_id, MAPLE_NOTICE_ALL, True)
            set_feature(room_id, MAPLE_EVENT, True)
            return "이 방에 메이플 공지·업데이트·이벤트를 모두 보낼게요. 중요 공지만 받으려면 !메이플알림 켜기"
        if arg in ("끄기", "꺼", "off"):
            for f in (MAPLE_NOTICE, MAPLE_NOTICE_ALL, MAPLE_EVENT):
                set_feature(room_id, f, False)
            return "메이플 알림을 껐어요."
        if is_enabled(room_id, MAPLE_NOTICE_ALL):
            state = "전체 공지"
        elif is_enabled(room_id, MAPLE_NOTICE):
            state = "중요 공지만"
        else:
            state = "꺼짐"
        return (f"메이플 알림: {state}\n"
                "!메이플알림 켜기: 업데이트 안내, 썬데이 메이플, 패치·임시 점검, 쇼케이스 + 마감 임박 이벤트\n"
                "!메이플알림 전체: 모든 공지 / !메이플알림 끄기")
    if name == "!메이플이벤트":
        return await list_events_text()
    if name == "!내보스":
        return await _my_bosses_command(room_id, sender, sender_id, args)
    return None


async def _my_bosses_command(room_id: int, sender: str, sender_id: int | None, args: list[str]) -> str:
    from app.services import maple_keys
    from app.services.report_service import is_admin

    ukey = maple_keys.user_key(sender_id)
    if ukey is None:
        # No stable KakaoTalk user id (e.g. the legacy /chat bridge): never tie a key to a nickname.
        if is_admin(room_id, sender) and not (args and args[0] in ("키삭제", "삭제", "등록", "키등록")):
            return await my_boss_status()
        return "카카오톡 사용자 정보를 확인할 수 없어서 개인 키를 쓸 수 없어요. 잠시 후 다시 시도해 주세요."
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
