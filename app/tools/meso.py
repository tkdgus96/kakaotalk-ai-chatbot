"""MapleStory(본편) meso price lookup via gamebit.co.kr.

The page is server-rendered: each server is a `<div class="ranking-item" ...>`
whose `data-name`, `data-slug`, `data-sid`, `data-price` and `data-rate`
attributes hold everything we need (layout as of 2026-12-08; the older
`changeServer(...)` onclick is gone).

Resilience: in-memory cache with a 30-minute fresh TTL. If a refresh fails
and a cached snapshot is still within 6 hours, we return it with `stale=true`
so the LLM can disclose the staleness. Past that, an explicit failure JSON.

Candle charts use gamebit's own chart endpoint (`fetch_chart`, the call the
page itself makes, cached 10 minutes). Every price fetch is also stored in
`meso_price` (app/services/meso_chart.py) and the feature watcher calls
`refresh()` every 10 minutes, so the chart can still be drawn from the bot's
own samples when that endpoint fails. The chart shows the main servers by
default, or the one server asked for.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta

import httpx
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.config import settings
from app.dependencies import logger
from app.services import meso_chart
from app.services.image_service import collect_generated_image

_URL = "https://gamebit.co.kr/maple"
# The page's chart calls this; used once per server by scripts/backfill_meso_prices.py.
_CHART_URL = "https://gamebit.co.kr/v3_get_chart_data.php"
_HEADERS = {"User-Agent": "Mozilla/5.0 (kakao-talk-ai-bot)", "Accept-Language": "ko"}
_FRESH_TTL = timedelta(minutes=30)
_STALE_MAX = timedelta(hours=6)

_ITEM_RE = re.compile(r'<div class="ranking-item\b[^"]*"([^>]*)>')
_ATTR_RE = re.compile(r'data-([a-z-]+)="([^"]*)"')
_LABEL_RE = re.compile(r"(\d{1,2}시\s*기준)")

CANONICAL = [
    "노바", "오로라", "크로아", "루나", "베라", "레드", "아케인",
    "이노시스", "유니온", "엘리시움", "스카니아", "제니스", "헬리오스", "에오스",
]

_ALIASES: dict[str, str] = {
    # Korean abbreviations users commonly type
    "스칸": "스카니아", "스캐니아": "스카니아",
    "제니": "제니스", "유니": "유니온", "엘리": "엘리시움",
    "이노": "이노시스", "헬": "헬리오스", "오로": "오로라",
    # English codes (gamebit's internal ids)
    "scania": "스카니아", "bera": "베라", "luna": "루나", "zenith": "제니스",
    "croa": "크로아", "elysium": "엘리시움", "inosys": "이노시스",
    "union": "유니온", "arcane": "아케인", "nova": "노바", "aurora": "오로라",
    "red": "레드", "helios": "헬리오스", "eos": "에오스",
}

_CACHE: dict = {"snap": None, "at": None}
_FETCH_LOCK = asyncio.Lock()


MAIN = "주요"


def _normalize_server(q: str | None) -> str | None:
    """Canonical Korean server name, MAIN for the main servers, or None for 전체."""
    s = (q or "").strip()
    if s in ("", "주요", "주요서버", "주요 서버", "기본"):
        return MAIN
    if s.lower() in ("전체", "all", "모두", "모든 서버"):
        return None
    if s in CANONICAL:
        return s
    low = s.lower()
    if low in _ALIASES:
        return _ALIASES[low]
    return s  # unknown; caller surfaces a "not found" payload


async def _fetch_gamebit() -> dict:
    async with httpx.AsyncClient(timeout=10, headers=_HEADERS, follow_redirects=True) as c:
        r = await c.get(_URL)
    r.raise_for_status()
    return parse_gamebit(r.text)


def parse_gamebit(html: str) -> dict:
    servers = []
    for attrs in _ITEM_RE.findall(html):
        d = dict(_ATTR_RE.findall(attrs))
        try:
            servers.append({
                "name_ko": d["name"],
                "name_en": d.get("slug", ""),
                "server_id": d.get("sid", ""),
                "price_won_per_eok": round(float(d["price"])),
                "change_percent": float(d.get("rate") or 0),
            })
        except (KeyError, ValueError):
            continue
    if not servers:
        raise RuntimeError("게임비트 HTML에서 서버 목록을 추출하지 못함 (구조 변경 가능성)")
    label_m = _LABEL_RE.search(html)
    return {
        "source": "gamebit",
        "snapshot_label": label_m.group(1) if label_m else None,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "servers": servers,
    }


_CHART_TTL = timedelta(minutes=10)
_CHART_CACHE: dict[tuple[str, str], tuple[datetime, list[dict]]] = {}


async def fetch_chart(server_id: str, kind: str = "day") -> list[dict]:
    """Gamebit's candles for one server (kind: "day" or "hour"), cached 10 minutes."""
    key = (str(server_id), kind)
    hit = _CHART_CACHE.get(key)
    if hit and datetime.now() - hit[0] < _CHART_TTL:
        return hit[1]
    async with httpx.AsyncClient(timeout=10, headers=_HEADERS, follow_redirects=True) as c:
        r = await c.get(_CHART_URL, params={"game": "maple", "sid": server_id, "type": kind})
    r.raise_for_status()
    rows = r.json()
    if not isinstance(rows, list):
        raise RuntimeError("게임비트 차트 응답 형식이 바뀜")
    _CHART_CACHE[key] = (datetime.now(), rows)
    return rows


async def fetch_daily_candles(server_id: str) -> list[dict]:
    return await fetch_chart(server_id, "day")


async def chart_series(names: list[str], by_name: dict[str, dict], daily: bool) -> dict:
    """server -> (candles, daily) from gamebit's chart. A server whose chart fails is left
    out, so render() draws it from the bot's own samples instead."""
    async def one(name: str):
        sid = (by_name.get(name) or {}).get("server_id")
        if not sid:
            return name, None
        try:
            rows = await fetch_chart(sid, "day" if daily else "hour")
        except Exception as e:
            logger.warning("gamebit chart failed for %s, using own samples: %s", name, e)
            return name, None
        series = meso_chart.from_api(rows, daily)
        return name, (series, daily) if len(series) >= meso_chart.MIN_CANDLES else None

    return {n: v for n, v in await asyncio.gather(*(one(n) for n in names)) if v}


async def _render_chart(names: list[str], snap: dict, daily: bool) -> str | None:
    by_name = {x["name_ko"]: x for x in snap["servers"]}
    try:
        series = await chart_series(names, by_name, daily)
        # A server whose chart failed falls back to the bot's own samples: hourly when
        # asked, otherwise whatever period its history allows.
        series = {n: series.get(n) or meso_chart.server_candles(n, daily=None if daily else False)
                  for n in names}
        return await asyncio.to_thread(meso_chart.render, names, by_name,
                                       snap.get("snapshot_label"), None, series)
    except Exception as e:
        logger.warning("meso chart failed: %s", e)
        return None


_HOURLY_WORDS = {"시간", "1시간", "시간봉", "1시간봉", "hour", "시간별"}
_DAILY_WORDS = {"일", "일봉", "day", "일별"}


def _split_period(args: list[str]) -> tuple[list[str], bool]:
    """(server words, daily). 'Hourly' words pick 1-hour candles; the default is daily."""
    daily, rest = True, []
    for a in args:
        if a.lower() in _HOURLY_WORDS:
            daily = False
        elif a.lower() not in _DAILY_WORDS:
            rest.append(a)
    return rest, daily


async def _fetch_and_record(now: datetime) -> dict:
    snap = await _fetch_gamebit()
    _CACHE["snap"], _CACHE["at"] = snap, now
    try:
        await asyncio.to_thread(meso_chart.record, snap["servers"])
    except Exception as e:
        logger.warning("meso price record failed: %s", e)
    return snap


async def refresh() -> None:
    """Fetch now and store the sample (feature watcher, every 10 minutes)."""
    async with _FETCH_LOCK:
        await _fetch_and_record(datetime.now())


async def _resolve_snapshot(now: datetime) -> tuple[dict, bool, timedelta]:
    """Return (snapshot, is_stale, age). Single-flight via _FETCH_LOCK so
    concurrent calls don't pile on the upstream."""
    if _CACHE["snap"] and now - _CACHE["at"] < _FRESH_TTL:
        return _CACHE["snap"], False, timedelta(0)
    async with _FETCH_LOCK:
        # re-check after acquiring the lock
        if _CACHE["snap"] and now - _CACHE["at"] < _FRESH_TTL:
            return _CACHE["snap"], False, timedelta(0)
        try:
            snap = await _fetch_and_record(now)
            return snap, False, timedelta(0)
        except Exception:
            if _CACHE["snap"] and now - _CACHE["at"] < _STALE_MAX:
                return _CACHE["snap"], True, now - _CACHE["at"]
            raise


def _price_line(x: dict) -> str:
    rate = x.get("change_percent") or 0
    mark = "▲" if rate > 0 else "▼" if rate < 0 else "-"
    return f"{x['name_ko']} {x['price_won_per_eok']:,}원 {mark}{abs(rate):.2f}%"


async def handle_meso_command(args: list[str]) -> tuple[str, list[str]]:
    """`!메소시세 [서버|전체] [시간]`: answered by code. No server shows the main servers;
    "시간" switches the chart from daily to 1-hour candles."""
    words, daily = _split_period(args)
    target = _normalize_server(" ".join(words))
    try:
        snap, stale, age = await _resolve_snapshot(datetime.now())
    except Exception as e:
        logger.warning("meso command failed: %s", e)
        return "메소 시세를 가져오지 못했어. 잠시 후 다시 해줘.", []
    by_name = {x["name_ko"]: x for x in snap["servers"]}
    if target is None:
        rows, chart = snap["servers"], list(meso_chart.MAIN_SERVERS)
    elif target == MAIN:
        rows = [by_name[n] for n in meso_chart.MAIN_SERVERS if n in by_name]
        chart = list(meso_chart.MAIN_SERVERS)
    elif target in by_name:
        rows, chart = [by_name[target]], [target]
    else:
        return f"'{target}' 서버를 못 찾았어. 서버: {', '.join(by_name)}", []
    lines = ["[메소 시세] 1억 메소당"] + [_price_line(x) for x in rows]
    note = "게임비트 기준"
    if snap.get("snapshot_label"):
        note += f", 변동률은 {snap['snapshot_label']}"
    if stale:
        note += f", {round(age.total_seconds() / 3600, 1)}시간 전 값"
    lines.append(f"({note})")
    b64 = await _render_chart(chart, snap, daily)
    return "\n".join(lines), [b64] if b64 else []


async def _attach_chart(config: RunnableConfig | None, servers: list[str], snap: dict,
                        daily: bool) -> bool:
    room_id = int((config or {}).get("configurable", {}).get("room_id", settings.playground_room_id))
    b64 = await _render_chart(servers, snap, daily)
    if not b64:
        return False
    collect_generated_image(room_id, b64)
    return True


@tool
async def get_maple_meso_price(config: RunnableConfig, server: str = "", period: str = "day") -> str:
    """메이플스토리(본편) 서버별 메소 시세를 1억당 원 기준으로 조회하고 캔들 차트 이미지를 방에 보낸다.
    server: 비우면 주요 서버(스카니아, 루나, 엘리시움). 특정 서버를 물으면 그 서버명
            (스카니아/베라/루나/제니스/크로아/엘리시움/이노시스/유니온/아케인/노바/오로라/
            레드/헬리오스/에오스). 모든 서버 목록을 원할 때만 "전체".
    period: 차트 주기. 기본 "day"(일봉 30일). "시간별", "오늘 흐름"처럼 짧은 흐름을 물으면 "hour"(1시간봉 48개).
    "메소 시세", "1억당 얼마", "메소 환율", "서버별 메소" 같은 질문에 사용.
    결과 JSON은 출처(게임비트), stale 여부, chart_sent를 포함. 답변엔 자연어로 짧게 요약하고
    "게임비트 기준" 한 줄을 덧붙일 것. chart_sent가 true면 차트는 이미 방에 보냈으니 숫자를 길게 나열하지 말 것."""
    now = datetime.now()
    target = _normalize_server(server)

    try:
        snap, stale, age = await _resolve_snapshot(now)
    except Exception as exc:
        return json.dumps(
            {"error": "메소 시세 조회 실패", "detail": str(exc)[:200], "stale_cache": False},
            ensure_ascii=False,
        )

    payload: dict = {
        "source": snap["source"],
        "snapshot_label": snap.get("snapshot_label"),
        "fetched_at": snap["fetched_at"],
        "stale": stale,
    }
    if stale:
        payload["stale_age_hours"] = round(age.total_seconds() / 3600, 1)

    chart_servers: list[str] = []
    if target is None:
        payload["servers"] = snap["servers"]
        chart_servers = list(meso_chart.MAIN_SERVERS)
    elif target == MAIN:
        payload["servers"] = [s for s in snap["servers"] if s["name_ko"] in meso_chart.MAIN_SERVERS]
        chart_servers = list(meso_chart.MAIN_SERVERS)
    else:
        match = next((s for s in snap["servers"] if s["name_ko"] == target), None)
        payload["server_query"] = server
        payload["server"] = match
        if match:
            chart_servers = [target]
        else:
            payload["available_servers"] = [s["name_ko"] for s in snap["servers"]]
    payload["chart_sent"] = bool(chart_servers) and await _attach_chart(
        config, chart_servers, snap, period.strip().lower() != "hour")
    return json.dumps(payload, ensure_ascii=False, indent=2)
