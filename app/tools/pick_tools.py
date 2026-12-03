"""LLM tools for random picks (app/services/menu_pick.py, app/services/lotto.py).

The model only passes the options; the pick, lotto numbers and odds come from
code, so a 6/45 ticket never gets a 56 and the odds are never guessed.
"""

import asyncio

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.services import lotto, menu_pick


@tool
def pick_one(options: list[str]) -> str:
    """후보 중 하나를 무작위로 골라 준다. "자담, 푸라닭, 처갓집 중에 뭐 먹지?", "평냉 vs 국밥 하나만 골라",
    "A랑 B 중에 골라줘"처럼 사용자가 후보를 직접 줬을 때만 쓴다. recommend_menu가 준 후보는 이 도구로 고르지 말고 직접 판단해 고른다. 고른 결과를 그대로 전하고, 한 줄 덧붙여도 된다.
    options: 사용자가 준 후보 이름들 (예: ["자담치킨", "푸라닭치킨", "처갓집양념치킨"])"""
    return menu_pick.pick_one_text(options)


@tool
async def recommend_menu(request: str = "", meal: str = "", city: str = "서울",
                         config: RunnableConfig = None) -> str:
    """식사 메뉴 추천에 필요한 정보를 모아 준다: 끼니, 계절, 오늘 날씨, 이 사람에게 최근 7일 안에 추천한 메뉴,
    조건에 맞는 후보 메뉴. "저메추", "점메추", "뭐 먹지", "ㅁㅁㅈ", "매운 거 추천", "가벼운 저녁"처럼
    후보 없이 메뉴 추천을 원할 때 쓴다. (후보를 사용자가 직접 주면 pick_one)
    request: 사용자가 말한 조건 그대로 (예: "매운 거", "국물", "가벼운 거"). 없으면 빈 문자열.
    meal: "아침"/"점심"/"저녁"/"야식" 중 사용자가 말한 끼니. 없으면 빈 문자열(현재 시각으로 정함).
    city: 날씨를 볼 도시. 사용자 기억에 사는 곳이 있으면 그 도시, 없으면 "서울".
    결과를 보고 메뉴 하나를 골라 이유를 한 줄로 말하고, 별로면 고를 후보 2개를 덧붙인다."""
    from datetime import datetime

    from app.recommendation import get_recent_recommendations, recommendation_user_key
    from app.tools.weather import get_weather

    cfg = (config or {}).get("configurable", {})
    room_id = int(cfg.get("room_id") or 0)
    user_key = recommendation_user_key(cfg.get("sender") or "", cfg.get("user_id"))
    now = datetime.now()
    meal = meal.strip() if meal.strip() in ("아침", "점심", "저녁", "야식") else menu_pick.meal_for(now)
    recent = (await asyncio.to_thread(get_recent_recommendations, room_id, user_key)) if room_id else []
    candidates, note = menu_pick.shortlist(request, meal, recent, now)
    try:
        weather = await get_weather.ainvoke({"city": city or "서울"})
        weather = " / ".join(line for line in weather.split("\n\n")[0].splitlines()[1:4])
    except Exception:
        weather = "모름"
    lines = [
        f"끼니: {meal} ({now:%H:%M}), 계절: {menu_pick.season_for(now)}",
        f"날씨({city or '서울'}): {weather}",
        f"최근 7일 이 사람에게 추천한 메뉴(다시 고르지 말 것): {', '.join(recent) if recent else '없음'}",
        f"후보(끼니·계절·조건 반영, 무작위 순서): {', '.join(candidates)}",
    ]
    if request.strip():
        lines.append(f"사용자 조건: {request.strip()}")
    if note:
        lines.append(note)
    lines.append("고르는 법: 위 요소와 사용자 기억(취향, 못 먹는 것)을 함께 보고 후보 중 하나를 고른다. "
                 "후보가 다 안 맞으면 조건에 맞는 다른 메뉴도 된다. 하나를 확실히 고르고 이유는 한 줄.")
    return "\n".join(lines)


@tool
def lotto_numbers(sets: int = 1) -> str:
    """로또 6/45 번호를 무작위로 뽑는다(1~45 중 6개). "로또 번호 골라줘", "이번주 로또 번호 예측해줘", "로또 5게임 뽑아줘".
    예측은 불가능하니 무작위라는 점을 그대로 전한다. sets: 게임 수 1~5"""
    return lotto.picks_text(sets)


@tool
def lotto_odds() -> str:
    """로또 6/45의 1~5등 당첨 확률을 정확히 계산해 준다. "로또 1등 확률", "당첨 확률 얼마야". 확률은 기억으로 말하지 말고
    이 결과 숫자를 그대로 쓴다. 지난 회차 당첨번호는 이 도구가 아니라 검색 도구로 찾는다."""
    return lotto.odds_text()
