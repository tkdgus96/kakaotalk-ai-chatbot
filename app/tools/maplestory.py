import asyncio
import json
import time
from datetime import datetime, timedelta

import httpx
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.boss.db import get_conn, init_schema
from app.boss.utils.week import now_kst
from app.config import settings
from app.dependencies import logger
from app.services.maple_power import (
    REQUIRED_DOCS,
    best_preset_power,
    describe_presets,
    format_power,
    growth_summary,
    stat_equivalents,
    what_if,
)
from app.services.room_features import post_to_room

_CONCURRENCY = 5
_DOC_CACHE_TTL = 600  # seconds; what-if questions often follow a lookup
_doc_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_PARTICLES = set("이가은는의도랑")


async def _get(client: httpx.AsyncClient, sem: asyncio.Semaphore, path: str, params: dict) -> dict:
    """One Nexon document. Missing or failed documents come back empty."""
    async with sem:
        for attempt in range(3):
            try:
                resp = await client.get(f"{settings.nexon_api_base}/{path}", params=params)
            except httpx.HTTPError as e:
                logger.warning("nexon %s failed: %s", path, e)
                return {}
            if resp.status_code == 429:
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            return resp.json() if resp.status_code == 200 else {}
    return {}


async def nexon_get(path: str, api_key: str | None = None, **params) -> dict:
    """A single Nexon Open API call (notices, guilds, rankings ...).
    `api_key` overrides the bot's key (users' own keys for account-only APIs)."""
    headers = {"x-nxopen-api-key": api_key or settings.nexon_api_key}
    async with httpx.AsyncClient(timeout=15.0, headers=headers) as client:
        return await _get(client, asyncio.Semaphore(1), path, params)


async def fetch_character_docs(character_name: str, date: str | None = None) -> dict | None:
    """All documents needed for the preset combat power, keyed by API path.
    `date` (YYYY-MM-DD) asks for that day's snapshot instead of the latest."""
    key = (character_name, date or "")
    cached = _doc_cache.get(key)
    if cached and time.monotonic() - cached[0] < _DOC_CACHE_TTL:
        return cached[1]
    headers = {"x-nxopen-api-key": settings.nexon_api_key}
    sem = asyncio.Semaphore(_CONCURRENCY)
    async with httpx.AsyncClient(timeout=15.0, headers=headers) as client:
        ocid = (await _get(client, sem, "id", {"character_name": character_name})).get("ocid")
        if not ocid and len(character_name) > 2 and character_name[-1] in _PARTICLES:
            # "온반이 스펙" -> the model sometimes keeps the particle in the name.
            ocid = (await _get(client, sem, "id", {"character_name": character_name[:-1]})).get("ocid")
        if not ocid:
            return None

        async def one(path: str) -> dict:
            params = {"ocid": ocid}
            if path == "character/skill":
                params["character_skill_grade"] = "0"
            if date:
                params["date"] = date
            return await _get(client, sem, path, params)

        results = await asyncio.gather(*(one(path) for path in REQUIRED_DOCS))
    docs = dict(zip(REQUIRED_DOCS, results))
    if not docs.get("character/basic", {}).get("character_name") and len(character_name) > 2 \
            and character_name[-1] in _PARTICLES:
        # A name like "온반이" can exist as an empty character; the user meant "온반".
        stripped = await fetch_character_docs(character_name[:-1], date)
        if stripped and stripped.get("character/basic"):
            return stripped
    if docs.get("character/basic"):
        _doc_cache[key] = (time.monotonic(), docs)
    return docs


@tool
async def lookup_maplestory_character(character_name: str) -> str:
    """메이플스토리 캐릭터 정보를 조회합니다. 유저가 메이플스토리 캐릭터의 스펙, 전투력, 레벨 등을 물어볼 때 사용하세요.

    결과의 "최고 프리셋 전투력"은 장비/하이퍼스탯/어빌리티/유니온 프리셋 조합 중 전투력이 가장 높은
    조합으로 계산한 값입니다. 전투력을 답할 때는 이 값을 기준으로 말하고, "현재 전투력"(지금 끼고 있는
    프리셋 기준, 넥슨 표기)과 다르면 둘 다 알려주세요. "추정"이라고 표시된 값은 추정치라고 말하세요."""
    docs = await fetch_character_docs(character_name)
    if not docs or not docs.get("character/basic"):
        return f"캐릭터 '{character_name}'을(를) 찾을 수 없습니다."

    basic = docs["character/basic"]
    info = {
        "캐릭터명": basic.get("character_name"),
        "월드": basic.get("world_name"),
        "직업": basic.get("character_class"),
        "레벨": basic.get("character_level"),
        "경험치율": f"{basic.get('character_exp_rate')}%",
        "길드": basic.get("character_guild_name") or "없음",
        "성별": basic.get("character_gender"),
    }

    try:
        power = best_preset_power(docs, now=datetime.now())
    except Exception as e:  # a parsing surprise must not break the whole lookup
        logger.warning("preset combat power failed for %s: %s", character_name, e)
        power = None

    if power and power.reported:
        info["현재 전투력"] = f"{format_power(power.reported)} ({power.reported:,})"
    if power and power.supported:
        if power.best_presets == power.current_presets and power.reliable:
            info["최고 프리셋 전투력"] = f"{format_power(power.best)} (현재 프리셋이 최고)"
        else:
            info["최고 프리셋 전투력"] = f"약 {format_power(power.best)} (추정)"
            info["최고 프리셋"] = describe_presets(power.best_presets)
            info["현재 프리셋"] = describe_presets(power.current_presets)
        if not power.reliable:
            info["참고"] = "넥슨 전투력과 장비 정보의 기록 시점이 달라 추정 오차가 클 수 있음"
    elif power and power.reason:
        info["최고 프리셋 전투력"] = f"계산 불가: {power.reason}"

    for stat in (docs.get("character/stat") or {}).get("final_stat", []):
        if stat["stat_name"] != "전투력":
            info[stat["stat_name"]] = stat["stat_value"]

    return json.dumps(info, ensure_ascii=False, indent=2)


def _not_found(name: str) -> str:
    return f"캐릭터 '{name}'을(를) 찾을 수 없습니다."


@tool
async def maple_spec_whatif(
    character_name: str,
    add_options: list[str] | None = None,
    remove_options: list[str] | None = None,
    replace_slot: str = "",
) -> str:
    """메이플 캐릭터에 옵션을 더하거나 빼거나 장비를 바꾸면 최고 프리셋 전투력이 얼마나 변하는지 계산합니다.
    "보공 40%랑 공격력 12% 중 뭐가 나아?", "모자 잠재를 공12 공9 공9로 바꾸면?", "이 반지 빼면?" 같은 질문에 사용하세요.
    여러 안을 비교할 때는 안마다 따로 호출해서 결과를 비교해 답하세요.

    add_options: 더할 옵션 줄. 잠재능력 표기 그대로. 예) ["보스 몬스터 데미지 +40%", "공격력 +12%", "DEX +9%", "크리티컬 데미지 +8%"]
    remove_options: 뺄 옵션 줄 (지금 있는 옵션을 바꿀 때 기존 줄). 같은 형식.
    replace_slot: 이 부위 장비를 통째로 빼고 계산합니다. 예) "모자", "무기", "반지1", "펜던트". 새 장비 옵션은 add_options에 넣으세요.
                  (세트 효과 변화는 반영하지 않습니다)"""
    docs = await fetch_character_docs(character_name)
    if not docs or not docs.get("character/basic"):
        return _not_found(character_name)
    try:
        r = what_if(docs, add_options, remove_options, replace_slot or None, now=datetime.now())
    except Exception as e:
        logger.warning("what-if failed for %s: %s", character_name, e)
        return "계산 중 오류가 났습니다."
    if not r.supported:
        return f"계산 불가: {r.reason}"
    lines = [
        f"[{character_name}] 최고 프리셋 기준 전투력 변화 (추정)",
        f"- 지금: {format_power(r.before)} ({describe_presets(r.before_presets)})",
        f"- 변경 후: {format_power(r.after)} ({describe_presets(r.after_presets)})",
        f"- 변화: {r.after - r.before:+,} ({r.change_pct:+.2f}%)",
    ]
    if replace_slot:
        lines.append(f"- 뺀 장비: {', '.join(r.removed_items) or f'{replace_slot} 부위 장비 없음'}")
    if r.after_presets != r.before_presets:
        lines.append("- 변경 후에는 최고 프리셋 조합이 바뀝니다.")
    return "\n".join(lines)


@tool
async def maple_stat_equivalents(character_name: str) -> str:
    """메이플 캐릭터 기준 '환산표'를 계산합니다. 공격력 1, 공격력 1%, 보스 데미지 1%, 크리티컬 데미지 1% 등이
    주스탯 몇과 같은지, 각각 전투력을 몇 % 올리는지 알려줍니다. "공1이 주스탯 몇이야?", "보공이랑 크뎀 중 뭐가 효율 좋아?",
    "환산 주스탯" 같은 질문에 사용하세요."""
    docs = await fetch_character_docs(character_name)
    if not docs or not docs.get("character/basic"):
        return _not_found(character_name)
    try:
        eq = stat_equivalents(docs, now=datetime.now())
    except Exception as e:
        logger.warning("equivalents failed for %s: %s", character_name, e)
        return "계산 중 오류가 났습니다."
    if not eq.get("supported"):
        return f"계산 불가: {eq.get('reason')}"
    unit = eq["unit"]
    lines = [
        f"[{character_name}] 환산표 (최고 프리셋 {describe_presets(eq['presets'])} 기준, 단위: {unit})",
        "옵션 | %적용 받는 주스탯 기준 | 고정 주스탯(심볼·유니온) 기준 | 전투력 상승",
    ]
    for label, fixed, scaled, pct in eq["rows"]:
        lines.append(f"- {label}: {scaled:,.1f} | {fixed:,.0f} | {pct:.2f}%")
    lines.append("장비 옵션의 주스탯은 % 적용을 받으므로 보통 첫 번째 기준으로 비교합니다.")
    return "\n".join(lines)


@tool
async def maple_growth(character_name: str, days: int = 30) -> str:
    """메이플 캐릭터가 N일 전보다 얼마나 성장했는지 비교합니다 (최고 프리셋 전투력, 넥슨 전투력, 레벨,
    스타포스, 아케인/어센틱포스). "한 달 동안 얼마나 컸어?", "지난주보다 전투력 얼마나 올랐어?"에 사용하세요.
    days: 비교할 기간(일). 1~180. 넥슨 데이터는 전날 기준으로 집계됩니다."""
    days = max(1, min(int(days or 30), 180))
    past_date = (now_kst() - timedelta(days=days)).date().isoformat()
    now_docs, past_docs = await asyncio.gather(
        fetch_character_docs(character_name), fetch_character_docs(character_name, past_date)
    )
    if not now_docs or not now_docs.get("character/basic"):
        return _not_found(character_name)
    if not past_docs or not past_docs.get("character/basic"):
        return f"{past_date} 기록이 없습니다. 기간을 줄여서 다시 물어봐 주세요."
    try:
        g = growth_summary(now_docs, past_docs, now=datetime.now())
    except Exception as e:
        logger.warning("growth failed for %s: %s", character_name, e)
        return "계산 중 오류가 났습니다."
    a, b = g["past"], g["now"]

    def row(label, key, fmt=lambda v: f"{v:,}"):
        if not a[key] and not b[key]:
            return None
        diff = b[key] - a[key]
        pct = f" ({diff / a[key] * 100:+.1f}%)" if a[key] and key in ("best", "reported") else ""
        return f"- {label}: {fmt(a[key])} -> {fmt(b[key])} ({diff:+,}){pct}"

    lines = [f"[{character_name}] {days}일 성장 ({past_date} -> 오늘)"]
    for item in (
        row("최고 프리셋 전투력", "best", format_power),
        row("넥슨 전투력(당시 프리셋)", "reported", format_power),
        row("레벨", "level", str),
        row("스타포스", "star_force", str),
        row("아케인포스", "arcane", str),
        row("어센틱포스", "authentic", str),
    ):
        if item:
            lines.append(item)
    return "\n".join(lines)


# ---------------------------------------------------------------- guild ranking

_guild_jobs: set[str] = set()


def _cached_power(name: str, day: str) -> dict | None:
    init_schema()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT payload FROM maple_power_cache WHERE character_name=? AND date=?", (name, day)
        ).fetchone()
    return json.loads(row["payload"]) if row else None


def _store_power(name: str, day: str, payload: dict) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO maple_power_cache (character_name, date, payload, created_at) VALUES (?, ?, ?, ?)",
            (name, day, json.dumps(payload, ensure_ascii=False), now_kst().isoformat()),
        )


async def _member_power(name: str, day: str) -> dict | None:
    cached = _cached_power(name, day)
    if cached:
        return cached
    docs = await fetch_character_docs(name)
    if not docs or not docs.get("character/basic"):
        return None
    basic = docs["character/basic"]
    try:
        p = best_preset_power(docs, now=datetime.now())
    except Exception as e:
        logger.warning("guild member power failed %s: %s", name, e)
        return None
    payload = {
        "name": name, "class": basic.get("character_class"), "level": basic.get("character_level"),
        "reported": p.reported, "best": p.best if p.supported else p.reported, "estimated": p.supported,
    }
    _store_power(name, day, payload)
    return payload


async def build_guild_ranking(guild_name: str, world_name: str) -> str:
    gid = (await nexon_get("guild/id", guild_name=guild_name, world_name=world_name)).get("oguild_id")
    if not gid:
        return f"'{world_name}' 월드에서 '{guild_name}' 길드를 찾지 못했어요."
    guild = await nexon_get("guild/basic", oguild_id=gid)
    members = list(guild.get("guild_member") or [])
    limit = settings.maple_guild_max_members
    skipped = max(0, len(members) - limit)
    day = now_kst().date().isoformat()
    rows = []
    for name in members[:limit]:
        row = await _member_power(name, day)
        if row and (row.get("level") or 0) >= 200:
            rows.append(row)
    rows.sort(key=lambda r: r["best"], reverse=True)
    lines = [f"[{guild_name} 길드 전투력 순위] 최고 프리셋 기준 (레벨 200 이상 {len(rows)}명)"]
    for i, r in enumerate(rows[:30], 1):
        lines.append(f"{i}. {r['name']} ({r['class']} {r['level']}) {format_power(r['best'])}")
    if len(rows) > 30:
        lines.append(f"... 외 {len(rows) - 30}명")
    if skipped:
        lines.append(f"(길드원이 많아 앞쪽 {limit}명만 집계했어요)")
    return "\n".join(lines)


async def _run_guild_job(key: str, room_id: int, guild_name: str, world_name: str) -> None:
    try:
        text = await build_guild_ranking(guild_name, world_name)
    except Exception as e:
        logger.exception("guild ranking failed %s: %s", key, e)
        text = f"{guild_name} 길드 순위 집계 중 오류가 났어요. 잠시 후 다시 시도해 주세요."
    finally:
        _guild_jobs.discard(key)
    post_to_room(room_id, text)


@tool
async def maple_guild_ranking(guild_name: str, world_name: str, config: RunnableConfig = None) -> str:
    """메이플 길드원들의 최고 프리셋 전투력 순위를 집계해서 몇 분 뒤 이 방에 올립니다.
    "우리 길드 전투력 순위", "길드원 스펙 순위" 같은 요청에 사용하세요. 길드 이름과 월드(예: 루나, 스카니아)가 필요합니다.
    호출하면 바로 끝나지 않으니, 사용자에게 '집계해서 올리겠다'고만 짧게 답하세요."""
    room_id = int((config or {}).get("configurable", {}).get("room_id") or settings.playground_room_id)
    key = f"{world_name}:{guild_name}"
    if key in _guild_jobs:
        return "이미 이 길드 순위를 집계하고 있어요. 끝나면 올릴게요."
    _guild_jobs.add(key)
    asyncio.create_task(_run_guild_job(key, room_id, guild_name, world_name))
    return f"{guild_name} 길드 순위를 집계하기 시작했어요. 길드원 수에 따라 몇 분 걸리고, 끝나면 이 방에 올릴게요."


@tool
async def get_maple_events() -> str:
    """지금 진행 중인 메이플스토리 이벤트 목록과 종료일을 넥슨 공식 공지에서 가져옵니다.
    "메이플 이벤트 뭐 있어?", "이번 주 끝나는 이벤트" 같은 질문에 사용하세요."""
    from app.services.maple_watch import list_events_text

    return await list_events_text()
