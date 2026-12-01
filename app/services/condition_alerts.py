"""Condition alerts: "삼성전자 7만 원 넘으면 알려줘", "내일 비 오면 아침에 알려줘".

Conditions are checked by code on a timer (no LLM): stock prices every few
minutes, rain once a day at the requested hour. A stock alert fires once; a rain
alert fires once unless it was set to repeat every day.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx

from app.boss.db import get_conn, init_schema
from app.boss.utils.week import now_kst
from app.config import settings
from app.dependencies import logger
from app.services.room_features import post_to_room

STOCK_ALERT_DAYS = 30
RAIN_POP = 0.5  # probability of precipitation that counts as "비 소식"
MAX_ACTIVE_PER_ROOM = 20


def _row_dict(row) -> dict:
    return {k: row[k] for k in row.keys()}


def _active_count(room_id: int) -> int:
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM condition_alert WHERE room_id=? AND status='ACTIVE'", (room_id,)
        ).fetchone()["n"]


def add_alert(room_id: int, created_by: str, kind: str, target: str, label: str, comparison: str = "",
              threshold: float | None = None, check_hour: int | None = None, repeat: bool = False,
              expires_at: datetime | None = None, last_value: float | None = None,
              skip_today: bool = False) -> int | None:
    """`skip_today` makes a daily check start tomorrow ("내일 비 오면")."""
    init_schema()
    if _active_count(room_id) >= MAX_ACTIVE_PER_ROOM:
        return None
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO condition_alert (room_id, created_by, kind, target, label, comparison, threshold,
                                         check_hour, repeat, status, last_value, expires_at, created_at,
                                         last_checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?)
            """,
            (room_id, created_by, kind, target, label, comparison, threshold, check_hour, 1 if repeat else 0,
             last_value, expires_at.isoformat() if expires_at else None, now_kst().isoformat(),
             now_kst().isoformat() if skip_today else None),
        )
        return int(cur.lastrowid)


def list_alerts(room_id: int) -> list[dict]:
    init_schema()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM condition_alert WHERE room_id=? AND status='ACTIVE' ORDER BY id", (room_id,)
        ).fetchall()
    return [_row_dict(r) for r in rows]


def cancel_alert(room_id: int, alert_id: int) -> bool:
    init_schema()
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE condition_alert SET status='CANCELLED' WHERE id=? AND room_id=? AND status='ACTIVE'",
            (alert_id, room_id),
        )
    return cur.rowcount > 0


def _set(alert_id: int, **fields) -> None:
    cols = ", ".join(f"{k}=?" for k in fields)
    with get_conn() as conn:
        conn.execute(f"UPDATE condition_alert SET {cols} WHERE id=?", (*fields.values(), alert_id))


def describe(alert: dict) -> str:
    if alert["kind"] == "stock":
        op = "이상" if alert["comparison"] == ">=" else "이하"
        return f"#{alert['id']} {alert['label']} {alert['threshold']:,.2f} {op}이면 알림"
    every = "매일" if alert["repeat"] else "한 번"
    return f"#{alert['id']} {alert['label']} 비 소식 {every} {alert['check_hour']:02d}시에 확인"


# --------------------------------------------------------------------- stocks

async def stock_quote(query: str) -> dict | None:
    """{"symbol", "name", "price", "currency"} from the existing quote tool, or None."""
    from app.tools.stock import get_stock_quote

    raw = await get_stock_quote.ainvoke({"symbol_or_name": query})
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    price = data.get("regularMarketPrice")
    if price is None:
        return None
    return {
        "symbol": data.get("symbol") or data.get("resolvedSymbol") or query,
        "name": data.get("shortName") or query,
        "price": float(price),
        "currency": data.get("currency") or "",
    }


def stock_condition_met(comparison: str, threshold: float, price: float) -> bool:
    return price >= threshold if comparison == ">=" else price <= threshold


async def check_stock_alerts(now: datetime | None = None) -> int:
    now = now or now_kst()
    init_schema()
    with get_conn() as conn:
        rows = [_row_dict(r) for r in conn.execute(
            "SELECT * FROM condition_alert WHERE kind='stock' AND status='ACTIVE'").fetchall()]
    fired = 0
    quotes: dict[str, dict | None] = {}
    for alert in rows:
        if alert["expires_at"] and datetime.fromisoformat(alert["expires_at"]) < now:
            _set(alert["id"], status="EXPIRED")
            post_to_room(alert["room_id"], f"[조건 알림 만료] {alert['label']} 조건이 {STOCK_ALERT_DAYS}일 동안 "
                                           f"충족되지 않아 알림을 종료했어요.", dedup_key=f"cond:expire:{alert['id']}")
            continue
        if alert["target"] not in quotes:
            try:
                quotes[alert["target"]] = await stock_quote(alert["target"])
            except Exception as e:
                logger.warning("condition stock quote failed %s: %s", alert["target"], e)
                quotes[alert["target"]] = None
        quote = quotes[alert["target"]]
        if not quote:
            continue
        _set(alert["id"], last_checked_at=now.isoformat(), last_value=quote["price"])
        if not stock_condition_met(alert["comparison"], alert["threshold"], quote["price"]):
            continue
        op = "넘었어요" if alert["comparison"] == ">=" else "내려왔어요"
        text = (f"[조건 알림] {alert['label']} 현재가 {quote['price']:,.2f}{quote['currency'] and ' ' + quote['currency']}, "
                f"설정한 {alert['threshold']:,.2f}을(를) {op}.")
        if post_to_room(alert["room_id"], text, dedup_key=f"cond:{alert['id']}:fired"):
            fired += 1
        _set(alert["id"], status="FIRED", fired_at=now.isoformat())
    return fired


# ----------------------------------------------------------------------- rain

async def rain_forecast(city: str, start: datetime, hours: int = 15) -> dict | None:
    """Highest precipitation probability in [start, start + hours) for `city`."""
    from app.tools.weather import CITY_ALIASES

    if not settings.openweather_api_key:
        return None
    q = CITY_ALIASES.get(city.strip(), city.strip())
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            "https://api.openweathermap.org/data/2.5/forecast",
            params={"q": q, "appid": settings.openweather_api_key, "units": "metric", "lang": "kr", "cnt": 16},
        )
    if resp.status_code != 200:
        return None
    return summarize_rain(resp.json().get("list") or [], start, hours)


def summarize_rain(slots: list[dict], start: datetime, hours: int = 15) -> dict:
    end = start + timedelta(hours=hours)
    best = {"pop": 0.0, "at": None, "desc": ""}
    for slot in slots:
        at = datetime.fromtimestamp(int(slot.get("dt", 0)), tz=start.tzinfo)
        if not (start - timedelta(hours=3) < at < end):
            continue
        weather = (slot.get("weather") or [{}])[0]
        wet = weather.get("main") in ("Rain", "Snow", "Drizzle", "Thunderstorm")
        pop = max(float(slot.get("pop") or 0.0), 1.0 if wet else 0.0)
        if pop > best["pop"]:
            best = {"pop": pop, "at": at, "desc": weather.get("description", "")}
    return best


def rain_due(alert: dict, now: datetime) -> bool:
    """True once per day at/after the alert's hour; skip the day it was created after that hour."""
    if now.hour < int(alert["check_hour"]):
        return False
    created = datetime.fromisoformat(alert["created_at"])
    if created.date() == now.date() and created.hour >= int(alert["check_hour"]):
        return False
    last = alert.get("last_checked_at")
    return not (last and datetime.fromisoformat(last).date() == now.date())


async def check_rain_alerts(now: datetime | None = None) -> int:
    now = now or now_kst()
    init_schema()
    with get_conn() as conn:
        rows = [_row_dict(r) for r in conn.execute(
            "SELECT * FROM condition_alert WHERE kind='rain' AND status='ACTIVE'").fetchall()]
    fired = 0
    for alert in rows:
        if not rain_due(alert, now):
            continue
        try:
            forecast = await rain_forecast(alert["target"], now)
        except Exception as e:
            logger.warning("condition rain forecast failed %s: %s", alert["target"], e)
            continue
        if forecast is None:
            continue
        _set(alert["id"], last_checked_at=now.isoformat(), last_value=forecast["pop"])
        if forecast["pop"] >= RAIN_POP:
            when = f" {forecast['at']:%H}시쯤" if forecast["at"] else ""
            text = (f"[비 소식] 오늘 {alert['label']}{when} {forecast['desc'] or '비'} 예보, "
                    f"강수확률 {forecast['pop'] * 100:.0f}%예요. 우산 챙기세요.")
            if post_to_room(alert["room_id"], text, dedup_key=f"cond:{alert['id']}:{now.date().isoformat()}"):
                fired += 1
            if not alert["repeat"]:
                _set(alert["id"], status="FIRED", fired_at=now.isoformat())
        elif not alert["repeat"]:
            # A one-shot "내일 비 오면" alert is done after its day was checked.
            _set(alert["id"], status="FIRED", fired_at=now.isoformat())
    return fired
