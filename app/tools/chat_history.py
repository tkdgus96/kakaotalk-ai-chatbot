from datetime import datetime, timedelta

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.llm_factory import text_of
from app.boss.utils.week import now_kst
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
    return text_of(response)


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
    return text_of(response)


@tool
async def search_chat_history(query: str, config: RunnableConfig, limit: int = 10) -> str:
    """현재 채팅방 과거 원문 로그에서 키워드로 관련 발언을 찾습니다."""
    target_room_id = _room(config)
    rows = search_chat_log(target_room_id, query, limit=limit)
    if not rows:
        return "관련 과거 발언을 찾지 못했습니다."
    return "\n".join(f"- {row}" for row in rows)


# ------------------------------------------------------------------ stats

@tool
async def chat_stats(period: str, config: RunnableConfig, scope: str = "people") -> str:
    """현재 채팅방의 대화 통계를 저장된 원문 기록에서 직접 센다 (LLM 추측이 아님).

    scope:
      - "people": **누가 얼마나 말했는지** (대화 점유율, 참여도, 수다왕, 말 많은 순위)
      - "room": 방 전체 통계 (대화량, 활발한 시간대·요일, 많이 나온 말, 사진·링크 수)
      - "me": 질문한 사람 본인의 통계 (내 메시지 수, 순위, 주로 말하는 시간, 많이 쓴 말)
    period: '오늘', '어제', '이번주', '지난주', '이번달', '최근 7일', '30일', '전체' 같은 기간.
            people는 비우면 오늘, room과 me는 비우면 최근 7일.
    결과를 그대로 보여주고 한 줄 정도만 덧붙여. 사람을 깎아내리는 평가는 하지 마."""
    import asyncio

    from app.services import room_stats
    from app.services.iris_service import get_bot_user_id

    conf = (config or {}).get("configurable", {})
    room_id = _room(config)
    try:
        bot_id = await get_bot_user_id()
    except Exception:
        bot_id = None
    if scope == "room":
        return await asyncio.to_thread(room_stats.room_text, room_id, period, bot_id)
    if scope == "me":
        return await asyncio.to_thread(room_stats.me_text, room_id, conf.get("user_id"),
                                       conf.get("sender") or "", period, bot_id)
    return await asyncio.to_thread(room_stats.people_text, room_id, period, bot_id)
