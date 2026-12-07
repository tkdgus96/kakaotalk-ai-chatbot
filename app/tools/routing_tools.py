"""`load_tools`: lets the model ask for a tool group that was not sent this turn.

Each turn only sends the core tools plus the groups the router picked
(app/tool_routing.py). If the router missed one, the model calls this tool and
the chat node binds that group on the next pass of the same turn.
"""

from __future__ import annotations

from langchain_core.tools import tool

# Group name -> what it covers (shown to the router and in the tool description).
TOOL_GROUP_TOPICS = {
    "maple": "메이플스토리: 캐릭터 조회, 전투력, 스펙 비교, 스타포스, 큐브(잠재능력), 길드, 이벤트, 메소 시세",
    "stock": "주식: 주가, 종목 비교, 종목 뉴스, 국내 증시 요약",
    "alarm": "알림: 리마인더, 매일·매주 반복 알림, 주가 조건 알림, 비 예보 알림 (등록, 목록, 취소)",
    "research": "자료 조사: URL·링크 읽기와 요약, 여러 출처 비교, 오래 걸리는 깊은 조사",
}


@tool
def load_tools(group: str) -> str:
    """지금 없는 도구 묶음을 불러온다. 필요한 도구가 목록에 없을 때만 호출해.
    group: maple(메이플스토리 캐릭터·전투력·스타포스·큐브·길드·이벤트·메소 시세),
    stock(주가·종목·증시), alarm(리마인더·반복 알림·주가/비 조건 알림 등록·목록·취소),
    research(URL 읽기·요약, 출처 비교, 깊은 조사)."""
    g = (group or "").strip().lower()
    if g not in TOOL_GROUP_TOPICS:
        return f"알 수 없는 묶음이야: {group}. 가능한 값: {', '.join(TOOL_GROUP_TOPICS)}"
    return f"{g} 도구를 불러왔어. 이제 그 도구를 호출해서 답해."
