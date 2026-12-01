"""Research that takes longer than one chat turn: answer now, post the report later."""

import asyncio
import json
import re

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.boss.utils.week import now_kst
from app.config import settings
from app.dependencies import light_llm, llm, logger
from app.services.room_features import post_to_room

DAILY_LIMIT_PER_SENDER = 5
_running_rooms: set[int] = set()

_PLAN = (
    "주제를 깊이 조사하려고 한다. 서로 겹치지 않는 웹 검색 질의 3개를 만들어라 "
    "(배경·현황, 핵심 쟁점이나 비교, 최신 동향이나 수치). JSON 배열로만 답해라. 예: [\"...\", \"...\", \"...\"]"
)
_REPORT = (
    "아래 조사 메모들을 바탕으로 카카오톡에 올릴 한국어 보고서를 써라.\n"
    "- 첫 줄에 한 문장 결론\n- 핵심 내용 4~7줄 (글머리표)\n- 확실하지 않은 내용은 그렇다고 표시\n"
    "- 마지막에 참고 출처 URL 최대 3개\n- 메모에 없는 수치·날짜를 만들지 마라. 1200자 이내."
)


def parse_queries(raw: str, topic: str) -> list[str]:
    match = re.search(r"\[.*\]", raw or "", re.S)
    queries = []
    if match:
        try:
            queries = [str(q).strip() for q in json.loads(match.group(0)) if str(q).strip()]
        except ValueError:
            queries = []
    return (queries or [topic])[:3]


async def run_research(topic: str) -> str:
    from app.tools.research import research_web

    plan = await light_llm.ainvoke([SystemMessage(content=_PLAN), HumanMessage(content=topic)])
    queries = parse_queries(plan.content if isinstance(plan.content, str) else str(plan.content), topic)
    notes = []
    for q in queries:
        try:
            notes.append(f"## {q}\n" + await research_web.ainvoke({"query": q, "max_sources": 3}))
        except Exception as e:
            logger.warning("deep research step failed %s: %s", q, e)
    if not notes:
        return f"'{topic}' 조사 중 자료를 찾지 못했어요."
    report = await llm.ainvoke([
        SystemMessage(content=_REPORT),
        HumanMessage(content=f"주제: {topic}\n\n" + "\n\n".join(notes)[:24000]),
    ])
    return str(report.content)


async def _job(room_id: int, topic: str) -> None:
    try:
        text = await run_research(topic)
        post_to_room(room_id, f"[조사 결과] {topic}\n\n{text}")
    except Exception as e:
        logger.exception("deep research failed: %s", e)
        post_to_room(room_id, f"'{topic}' 조사 중 오류가 났어요. 잠시 후 다시 맡겨 주세요.")
    finally:
        _running_rooms.discard(room_id)


@tool
async def start_deep_research(topic: str, config: RunnableConfig = None) -> str:
    """시간이 걸리는 심층 조사를 맡아서, 몇 분 뒤 결과 보고서를 이 방에 올립니다.
    "~에 대해 자세히 조사해서 정리해줘", "~ 깊게 알아봐줘", "리서치해서 나중에 알려줘"처럼
    한 번의 검색으로 부족한 조사 요청에 사용하세요. 간단한 사실 질문에는 쓰지 마세요.
    호출하면 바로 끝나지 않으니, 사용자에게 '조사해서 올리겠다'고만 짧게 답하세요."""
    from app.services.usage_service import allow

    cfg = (config or {}).get("configurable", {})
    room_id = int(cfg.get("room_id") or settings.playground_room_id)
    sender = str(cfg.get("sender") or "")
    if room_id in _running_rooms:
        return "이 방에서 진행 중인 조사가 있어요. 끝나면 다음 조사를 맡겨 주세요."
    if not allow(f"deep_research:{sender}", now_kst().date().isoformat(), DAILY_LIMIT_PER_SENDER):
        return f"심층 조사는 한 사람당 하루 {DAILY_LIMIT_PER_SENDER}번까지예요."
    _running_rooms.add(room_id)
    asyncio.create_task(_job(room_id, topic))
    return f"'{topic}' 조사를 시작했어요. 몇 분 뒤 이 방에 정리해서 올릴게요."
