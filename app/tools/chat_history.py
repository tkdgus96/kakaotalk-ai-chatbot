import re
from collections import Counter
from datetime import datetime, timedelta

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.boss.utils.week import now_kst
from app.boss.db import get_conn
from app.chat_log import get_chat_log_between, search_chat_log
from app.config import settings
from app.dependencies import llm


def _date_window(period: str) -> tuple[str, datetime, datetime]:
    text = (period or "").strip()
    today = now_kst().replace(hour=0, minute=0, second=0, microsecond=0)
    if "어제" in text or text.lower() == "yesterday":
        return "어제", today - timedelta(days=1), today
    if "오늘" in text or text.lower() == "today":
        return "오늘", today, today + timedelta(days=1)
    if "그제" in text:
        start = today - timedelta(days=2)
        return "그제", start, start + timedelta(days=1)
    return "오늘", today, today + timedelta(days=1)


def _room(config: RunnableConfig | None) -> int:
    """The room this turn belongs to, injected by the graph. The LLM never picks it:
    when it left room_id empty the tools read the playground room and answered
    "no chat log today" for a busy room."""
    room = (config or {}).get("configurable", {}).get("room_id")
    return int(room) if room is not None else settings.playground_room_id


def _log_iso(dt: datetime) -> str:
    return dt.replace(tzinfo=None).isoformat()


@tool
async def summarize_chat_history(period: str, config: RunnableConfig) -> str:
    """현재 채팅방의 특정 날짜 원문 로그를 요약합니다.

    period는 '오늘', '어제', '그제' 중 하나를 우선 사용하세요.
    """
    target_room_id = _room(config)
    label, start, end = _date_window(period)
    rows = get_chat_log_between(target_room_id, _log_iso(start), _log_iso(end), limit=3000)
    date_text = f"{start:%Y-%m-%d} 00:00 ~ {end:%Y-%m-%d} 00:00 KST"
    if not rows:
        return f"{label}({date_text}) 채팅 로그가 없습니다. 다른 날짜 내용으로 추측하지 마세요."
    if len(rows) <= 3:
        joined_short = "\n".join(f"- {row}" for row in rows)
        return (
            f"{label}({date_text})에는 기록된 메시지가 {len(rows)}개 있습니다.\n"
            "메시지가 적어서 원문 중심으로 정리합니다.\n"
            f"{joined_short}"
        )

    if len(rows) > 700:
        return await _summarize_long_rows(label, date_text, rows)

    joined = "\n".join(rows)
    response = await llm.ainvoke(
        [
            SystemMessage(
                content=(
                    "너는 채팅방 회고 요약 도우미다. 제공된 원문 로그만 근거로 "
                    "핵심 주제, 결정사항, 할 일, 언급된 사람/일정을 간결하게 요약해라. "
                    "다른 날짜나 기억을 섞지 마라."
                )
            ),
            HumanMessage(content=f"대상: {label} ({date_text})\n\n[원문 로그]\n{joined}"),
        ]
    )
    return str(response.content)


async def _summarize_long_rows(label: str, date_text: str, rows: list[str]) -> str:
    chunk_size = 250
    chunks = [rows[i : i + chunk_size] for i in range(0, len(rows), chunk_size)]
    summaries: list[str] = []
    for idx, chunk in enumerate(chunks, start=1):
        response = await llm.ainvoke(
            [
                SystemMessage(
                    content=(
                        "너는 채팅 로그 압축기다. 제공된 원문만 근거로 핵심 주제, "
                        "결정사항, 할 일, 명시적 불확실성을 10줄 이내로 요약해라. "
                        "다른 날짜나 기억을 섞지 마라."
                    )
                ),
                HumanMessage(content=f"대상: {label} ({date_text}) 구간 {idx}/{len(chunks)}\n\n[원문 로그]\n" + "\n".join(chunk)),
            ]
        )
        summaries.append(f"[구간 {idx}]\n{response.content}")

    response = await llm.ainvoke(
        [
            SystemMessage(
                content=(
                    "너는 채팅방 회고 요약 도우미다. 구간별 요약만 근거로 전체 하루를 요약해라. "
                    "핵심 주제, 결정사항, 할 일, 언급된 사람/일정을 간결하게 정리하고, "
                    "근거가 약한 내용은 불확실하다고 표시해라."
                )
            ),
            HumanMessage(
                content=(
                    f"대상: {label} ({date_text})\n"
                    f"원문 메시지 수: {len(rows)}개\n\n[구간별 요약]\n"
                    + "\n\n".join(summaries)
                )
            ),
        ]
    )
    return str(response.content)


@tool
async def search_chat_history(query: str, config: RunnableConfig, limit: int = 10) -> str:
    """현재 채팅방 과거 원문 로그에서 키워드로 관련 발언을 찾습니다."""
    target_room_id = _room(config)
    rows = search_chat_log(target_room_id, query, limit=limit)
    if not rows:
        return "관련 과거 발언을 찾지 못했습니다."
    return "\n".join(f"- {row}" for row in rows)


# ------------------------------------------------------------ participation

# The bot account shows up as "Iris" (the bridge) in the log; never count it.
BOT_SENDERS = {"온반봇", "Iris"}


def _participation_window(period: str) -> tuple[str, datetime, datetime]:
    text = (period or "").strip().replace(" ", "")
    today = now_kst().replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = today + timedelta(days=1)
    if "어제" in text:
        return "어제", today - timedelta(days=1), today
    if "그제" in text:
        return "그제", today - timedelta(days=2), today - timedelta(days=1)
    if "이번주" in text:
        start = today - timedelta(days=today.weekday())
        return "이번 주(월요일부터)", start, tomorrow
    if "이번달" in text:
        return "이번 달", today.replace(day=1), tomorrow
    if "한달" in text or "한 달" in period:
        return "최근 30일", today - timedelta(days=29), tomorrow
    if "일주일" in text:
        return "최근 7일", today - timedelta(days=6), tomorrow
    m = re.search(r"(\d+)일", text)
    if m:
        days = max(1, min(int(m.group(1)), 365))
        return f"최근 {days}일", today - timedelta(days=days - 1), tomorrow
    return "오늘", today, tomorrow


def participation_stats(
    room_id: int, start: datetime, end: datetime, bot_user_id: int | None = None
) -> tuple[list[tuple[str, int]], int]:
    """Messages per person in the room between start and end, most active first.

    Members put their weight in the nickname and change it daily, and reuse each
    other's old nicknames, so a message is credited to the user id that wore the
    nickname at that time (user_alias first_seen..last_seen) and shown under that
    user's latest nickname. Senders with no alias row are counted by nickname."""
    s_iso, e_iso = _log_iso(start), _log_iso(end)
    with get_conn() as conn:
        msgs = conn.execute(
            "SELECT sender, created_at FROM chat_log_fts WHERE room_id=? AND created_at >= ? AND created_at < ?",
            (str(room_id), s_iso, e_iso),
        ).fetchall()
        aliases = conn.execute(
            "SELECT user_id, sender, first_seen, last_seen FROM user_alias WHERE room_id=?", (room_id,)
        ).fetchall()
    by_sender: dict[str, list] = {}
    latest: dict[int, tuple[str, str]] = {}
    for a in aliases:
        by_sender.setdefault(a["sender"], []).append(a)
        if a["user_id"] not in latest or a["last_seen"] > latest[a["user_id"]][0]:
            latest[a["user_id"]] = (a["last_seen"], a["sender"])

    counts: Counter = Counter()
    for m in msgs:
        sender = m["sender"]
        if sender in BOT_SENDERS:
            continue
        cands = by_sender.get(sender) or []
        if not cands:
            counts[f"name:{sender}"] += 1
            continue
        at = (m["created_at"] or "")[:19]
        user = next((c for c in cands if c["first_seen"][:19] <= at <= c["last_seen"][:19]), None)
        user = user or max(cands, key=lambda c: c["last_seen"])
        if bot_user_id is not None and user["user_id"] == bot_user_id:
            continue
        counts[f"id:{user['user_id']}"] += 1

    def label(key: str) -> str:
        kind, _, val = key.partition(":")
        return latest[int(val)][1] if kind == "id" and int(val) in latest else val

    ranked = [(label(k), n) for k, n in counts.most_common()]
    return ranked, sum(counts.values())


def format_participation(label: str, ranked: list[tuple[str, int]], total: int, top: int = 10) -> str:
    if not total:
        return f"{label} 동안 이 방에 기록된 메시지가 없어요."
    lines = [f"[대화 점유율] {label} · 메시지 {total:,}개 · {len(ranked)}명"]
    for i, (name, n) in enumerate(ranked[:top], 1):
        lines.append(f"{i}. {name} - {n:,}개 ({n / total * 100:.1f}%)")
    rest = ranked[top:]
    if rest:
        n = sum(c for _, c in rest)
        lines.append(f"그 외 {len(rest)}명 - {n:,}개 ({n / total * 100:.1f}%)")
    lines.append("닉네임이 바뀐 사람은 같은 사람으로 합쳐서 가장 최근 닉네임으로 보여줘요. 봇 메시지는 빼고 셌어요.")
    return "\n".join(lines)


@tool
async def chat_participation(period: str, config: RunnableConfig) -> str:
    """현재 채팅방에서 **누가 얼마나 말했는지**(대화 점유율, 참여도, 수다왕, 말 많은 순위)를 메시지 수와 비율로 센다.
    LLM 추측이 아니라 저장된 원문 기록을 직접 센 결과다.

    period: '오늘'(기본), '어제', '이번주', '이번달', '최근 7일', '30일' 같은 기간.
    결과 표를 그대로 보여주고, 한 줄 정도만 덧붙여. 사람을 깎아내리는 평가는 하지 마."""
    import asyncio

    from app.services.iris_service import get_bot_user_id

    room_id = _room(config)
    label, start, end = _participation_window(period)
    try:
        bot_id = await get_bot_user_id()
    except Exception:
        bot_id = None
    ranked, total = await asyncio.to_thread(participation_stats, room_id, start, end, bot_id)
    return format_participation(label, ranked, total)
