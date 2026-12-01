from datetime import timedelta

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.boss.utils.week import now_kst
from app.config import settings
from app.services import condition_alerts as ca


def _room_sender(config: RunnableConfig | None) -> tuple[int, str]:
    cfg = (config or {}).get("configurable", {})
    return int(cfg.get("room_id") or settings.playground_room_id), str(cfg.get("sender") or "")


@tool
async def create_price_alert(stock: str, condition: str, price: float, config: RunnableConfig = None) -> str:
    """주가가 특정 가격 이상/이하가 되면 이 방에 알려주는 조건 알림을 만듭니다.
    "삼성전자 7만 원 넘으면 알려줘", "테슬라 300달러 밑으로 떨어지면 알려줘" 같은 요청에 사용하세요.
    stock: 종목명 또는 심볼 (예: 삼성전자, TSLA)
    condition: "이상" 또는 "이하" (넘으면/돌파하면=이상, 떨어지면/밑으로=이하)
    price: 기준 가격 (원화 종목은 원, 해외 종목은 그 통화 단위)"""
    room_id, sender = _room_sender(config)
    quote = await ca.stock_quote(stock)
    if not quote:
        return f"'{stock}' 시세를 찾지 못했어요. 종목명이나 심볼을 다시 알려주세요."
    comparison = ">=" if condition.strip() in ("이상", "넘으면", "초과", ">=", ">") else "<="
    if ca.stock_condition_met(comparison, price, quote["price"]):
        return (f"{quote['name']} 현재가가 {quote['price']:,.2f}{quote['currency'] and ' ' + quote['currency']}라 "
                f"이미 조건을 만족해요. 알림은 만들지 않았어요.")
    alert_id = ca.add_alert(
        room_id, sender, "stock", quote["symbol"], quote["name"], comparison, float(price),
        expires_at=now_kst() + timedelta(days=ca.STOCK_ALERT_DAYS), last_value=quote["price"],
    )
    if alert_id is None:
        return f"이 방에는 조건 알림을 {ca.MAX_ACTIVE_PER_ROOM}개까지만 만들 수 있어요."
    op = "이상" if comparison == ">=" else "이하"
    return (f"조건 알림 #{alert_id}: {quote['name']}이(가) {price:,.2f} {op}이 되면 알려줄게요 "
            f"(현재 {quote['price']:,.2f}, 5분마다 확인, {ca.STOCK_ALERT_DAYS}일 뒤 자동 종료).")


@tool
async def create_rain_alert(city: str = "서울", hour: int = 7, day: str = "내일", repeat: bool = False,
                            config: RunnableConfig = None) -> str:
    """비(눈) 예보가 있으면 정해진 시각에 이 방에 알려주는 조건 알림을 만듭니다.
    "내일 비 오면 아침에 알려줘", "비 오는 날마다 7시에 알려줘" 같은 요청에 사용하세요.
    city: 도시 (기본 서울)
    hour: 확인해서 알려줄 시각(0~23시, 기본 7시)
    day: "오늘" 또는 "내일" (처음 확인할 날)
    repeat: true면 매일 확인, false면 한 번만"""
    room_id, sender = _room_sender(config)
    hour = max(0, min(int(hour), 23))
    skip_today = day.strip() == "내일"
    if not skip_today and now_kst().hour >= hour and not repeat:
        return f"오늘 {hour}시는 이미 지났어요. 시각이나 날짜를 다시 알려주세요."
    alert_id = ca.add_alert(room_id, sender, "rain", city, city, check_hour=hour, repeat=repeat, skip_today=skip_today)
    if alert_id is None:
        return f"이 방에는 조건 알림을 {ca.MAX_ACTIVE_PER_ROOM}개까지만 만들 수 있어요."
    when = "매일" if repeat else ("내일" if skip_today else "오늘")
    return f"조건 알림 #{alert_id}: {when} {hour:02d}시에 {city} 예보를 확인해서 비 소식이 있으면 알려줄게요."


@tool
async def list_condition_alerts(config: RunnableConfig = None) -> str:
    """이 방의 조건 알림(주가, 비 예보) 목록을 보여줍니다."""
    room_id, _ = _room_sender(config)
    alerts = ca.list_alerts(room_id)
    if not alerts:
        return "등록된 조건 알림이 없어요."
    return "\n".join(ca.describe(a) for a in alerts)


@tool
async def cancel_condition_alert(alert_id: int, config: RunnableConfig = None) -> str:
    """조건 알림을 번호로 취소합니다."""
    room_id, _ = _room_sender(config)
    if ca.cancel_alert(room_id, int(alert_id)):
        return f"조건 알림 #{alert_id}를 취소했어요."
    return "취소할 조건 알림을 찾지 못했어요. 목록에서 번호를 확인해 주세요."
