import asyncio
import json
from datetime import datetime

import httpx
from langchain_core.tools import tool

from app.config import settings
from app.dependencies import logger
from app.services.maple_power import REQUIRED_DOCS, best_preset_power, describe_presets, format_power

_CONCURRENCY = 5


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


async def fetch_character_docs(character_name: str) -> dict | None:
    """All documents needed for the preset combat power, keyed by API path."""
    headers = {"x-nxopen-api-key": settings.nexon_api_key}
    sem = asyncio.Semaphore(_CONCURRENCY)
    async with httpx.AsyncClient(timeout=15.0, headers=headers) as client:
        ocid = (await _get(client, sem, "id", {"character_name": character_name})).get("ocid")
        if not ocid:
            return None

        async def one(path: str) -> dict:
            params = {"ocid": ocid}
            if path == "character/skill":
                params["character_skill_grade"] = "0"
            return await _get(client, sem, path, params)

        results = await asyncio.gather(*(one(path) for path in REQUIRED_DOCS))
    return dict(zip(REQUIRED_DOCS, results))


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
