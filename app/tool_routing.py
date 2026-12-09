"""Send only the tools a turn needs.

The 54 tool schemas are ~10k tokens, about 70% of the fixed input of every chat
call (2026-12-07). Each turn now sends the core tools plus the groups a cheap
model picks from the question, the recent conversation and the replied-to
message. Keyword hints are added to its pick, so a plain "스타포스" never depends
on the model. If the router fails or times out, every tool is sent (the old
behaviour). If it misses a group, the model calls `load_tools` and gets it on the
next pass of the same turn.

The classification runs next to memory retrieval (graph.retrieve), so it adds
little or no wait.

Off by default (ENABLE_TOOL_ROUTING=false) since 2026-12-09. The tool schemas
sit at the very start of the prompt, so each tool combination is its own cache
prefix: with routing on, most first passes missed the cache and paid the 1.25x
write rate on ~12k tokens. GPT-6 models keep the cache for 24h, so sending every
tool is read back at the cached rate (1/20) on almost every turn, which costs
less than sending fewer tools uncached.
"""

from __future__ import annotations

import asyncio
import json
import re

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.config import settings
from app.dependencies import light_llm, logger
from app.llm_factory import text_of
from app.tools import tools as ALL_TOOLS
from app.tools.routing_tools import TOOL_GROUP_TOPICS

GROUPS: dict[str, tuple[str, ...]] = {
    "maple": ("lookup_maplestory_character", "maple_spec_whatif", "maple_stat_equivalents", "maple_growth",
              "maple_guild_ranking", "get_maple_events", "get_maple_meso_price", "starforce_simulate",
              "cube_simulate"),
    "stock": ("get_stock_quote", "get_stock_snapshot", "get_stock_news", "compare_stocks",
              "summarize_korean_stock_market"),
    "alarm": ("create_reminder", "list_reminders", "cancel_reminder", "schedule_recurring_reminder",
              "list_recurring_reminders", "cancel_recurring_reminder", "create_price_alert",
              "create_rain_alert", "list_condition_alerts", "cancel_condition_alert"),
    "research": ("read_url", "summarize_url", "research_web", "compare_sources", "start_deep_research"),
}
_GROUPED = {name for names in GROUPS.values() for name in names}
# Everything else is always sent: search, weather, calculator, dates, currency,
# memory, chat history and stats, menu/pick/lotto, images, bill split, load_tools.
CORE = tuple(t.name for t in ALL_TOOLS if t.name not in _GROUPED)

_KEYWORDS = {
    "maple": re.compile(r"메이플|스타포스|스포|큐브|윗잠|에디|잠재|전투력|보공|길드|메소|보스|유니온|"
                        r"\d{3}\s*제|\d+\s*성|레벨|캐릭|직업"),
    "stock": re.compile(r"주가|주식|종목|코스피|코스닥|나스닥|증시|시총|상장|배당|ETF", re.I),
    "alarm": re.compile(r"알려\s*줘|알림|리마인|깨워|예약|매일|매주|되면|넘으면|떨어지면|비\s*오면|목록|취소"),
    "research": re.compile(r"https?://|링크|기사|논문|출처|조사|리서치|비교해"),
}

_ROUTER_SYS = (
    "너는 카카오톡 단톡방 봇의 도구 분류기야. 이번 질문에 답하려면 어떤 도구 묶음이 필요한지 골라.\n"
    + "\n".join(f"- {name}: {topic}" for name, topic in TOOL_GROUP_TOPICS.items())
    + "\n검색, 날씨, 계산, 날짜, 환율, 기억, 대화 기록과 통계, 메뉴 추천, 골라, 로또, 이미지, 정산은 "
    "항상 있으니 고르지 마. 필요한 묶음이 없으면 빈 목록. 애매하면 포함해. "
    "질문이 '그거', '아까 그 캐릭터'처럼 앞 대화를 가리키면 앞 대화의 주제로 판단해.\n"
    'JSON으로만 답해: {"groups": ["maple"]}'
)
_ROUTER_TIMEOUT_S = 8.0


def keyword_groups(text: str) -> set[str]:
    return {name for name, pattern in _KEYWORDS.items() if pattern.search(text or "")}


def _recent_lines(messages: list, limit: int = 4, chars: int = 200) -> str:
    """The last few turns before the current question, short."""
    lines = []
    for m in messages[:-1][-limit:]:
        who = "사용자" if isinstance(m, HumanMessage) else "봇" if isinstance(m, AIMessage) else None
        text = text_of(m).strip().replace("\n", " ")
        if who and text:
            lines.append(f"{who}: {text[:chars]}")
    return "\n".join(lines)


async def classify(messages: list, query: str, quoted: str = "") -> set[str] | None:
    """Groups for this turn, or None (send every tool) when routing is off or fails."""
    if not settings.enable_tool_routing:
        return None
    recent = _recent_lines(messages)
    hint = keyword_groups(" ".join((query, quoted)))
    parts = []
    if recent:
        parts.append(f"[앞 대화]\n{recent}")
    if quoted:
        parts.append(f"[답장 대상 메시지]\n{quoted[:300]}")
    parts.append(f"[질문]\n{query[:500]}")
    try:
        resp = await asyncio.wait_for(
            light_llm.ainvoke(
                [SystemMessage(content=_ROUTER_SYS), HumanMessage(content="\n\n".join(parts))],
                config={"metadata": {"usage_kind": "tool_route"}},
            ),
            timeout=_ROUTER_TIMEOUT_S,
        )
        m = re.search(r"\{.*\}", text_of(resp), re.S)
        picked = json.loads(m.group(0)).get("groups") if m else None
        if not isinstance(picked, list):
            return None
        return hint | {g for g in picked if g in GROUPS}
    except Exception as e:
        logger.warning("tool routing failed, sending every tool: %s", e)
        return None


def loaded_this_turn(messages: list) -> set[str]:
    """Groups the model asked for with load_tools since the last user message."""
    groups: set[str] = set()
    for m in reversed(messages):
        if isinstance(m, HumanMessage):
            break
        if isinstance(m, AIMessage):
            for call in m.tool_calls or []:
                if call.get("name") == "load_tools":
                    g = str((call.get("args") or {}).get("group", "")).strip().lower()
                    if g in GROUPS:
                        groups.add(g)
    return groups


def tools_for(groups: frozenset[str]) -> list:
    """Core tools first, then the groups in a fixed order (stable prompt-cache prefix)."""
    wanted = set(CORE)
    for g in GROUPS:
        if g in groups:
            wanted.update(GROUPS[g])
    return [t for t in ALL_TOOLS if t.name in wanted]


__all__ = ["CORE", "GROUPS", "classify", "keyword_groups", "loaded_this_turn", "tools_for"]
