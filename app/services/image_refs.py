"""Find reference images so a drawing looks like the thing that was asked for.

The image model does not know what "온반", "김치니오" or "검은마법사" look like,
so before a paid generation the tool can attach references:

- MapleStory characters: the character's current look from the Nexon API
  (exact, free). The 300x300 sprite is cropped and enlarged with hard pixels.
- Named things (a boss, an item, a dish, a place): a Naver image search. The
  first few results are checked in one call by the light vision model, which
  picks the one that really shows the subject and rejects photos of real people.

Every function returns None instead of raising; a missing reference just means
the drawing falls back to the text prompt.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
from dataclasses import dataclass

import httpx
from langchain_core.messages import HumanMessage

from app.config import settings
from app.dependencies import light_llm, logger

MAX_REFS = 3
SEARCH_CANDIDATES = 4
MIN_SIDE = 160


@dataclass
class Reference:
    raw: bytes
    mime: str
    label: str      # what the model should take from it, used in the prompt
    source: str     # for the reply: "첨부 이미지", "넥슨 캐릭터 이미지", "검색 이미지"


# ----------------------------------------------------------------- MapleStory

def _enlarge_sprite(raw: bytes, scale: int = 3) -> bytes:
    """Crop the transparent margin of a Nexon sprite and enlarge it without blur."""
    from PIL import Image

    im = Image.open(io.BytesIO(raw)).convert("RGBA")
    box = im.getbbox()
    if box:
        im = im.crop(box)
    im = im.resize((im.width * scale, im.height * scale), Image.NEAREST)
    canvas = Image.new("RGBA", (im.width + 80, im.height + 80), (255, 255, 255, 255))
    canvas.alpha_composite(im, (40, 40))
    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, format="PNG")
    return buf.getvalue()


async def maple_character_ref(name: str) -> Reference | None:
    from app.tools.maplestory import nexon_get

    name = name.strip()
    if not name or not settings.nexon_api_key:
        return None
    try:
        ocid = (await nexon_get("id", character_name=name)).get("ocid")
        if not ocid:
            return None
        basic = await nexon_get("character/basic", ocid=ocid)
        url = basic.get("character_image")
        if not url:
            return None
        async with httpx.AsyncClient(timeout=15.0) as client:
            res = await client.get(url)
        if res.status_code != 200:
            return None
        job = basic.get("character_class") or ""
        return Reference(
            raw=_enlarge_sprite(res.content), mime="image/png",
            label=(f"MapleStory character '{name}' ({job}) as a small pixel sprite: keep the hair, "
                   "outfit, colors and accessories, but redraw it in the requested style; do not copy "
                   "the pixel-art look unless pixel art is asked for"),
            source=f"{name} 넥슨 캐릭터 이미지",
        )
    except Exception as e:
        logger.warning("maple character ref failed for %s: %s", name, e)
        return None


# --------------------------------------------------------------- web search

def _thumb_b64(raw: bytes, side: int = 384) -> str | None:
    from PIL import Image

    try:
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        if min(im.size) < MIN_SIDE:
            return None
        im.thumbnail((side, side))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=80)
        return base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


_PICK_PROMPT = (
    "아래 {n}장의 이미지 중에서 '{query}'의 생김새를 가장 정확하게 보여주는 것을 하나 골라라. "
    "대상이 아니거나, 글자·광고·여러 장 합친 이미지가 대부분이면 고르지 마라. "
    "실제 사람의 사진(연예인, 일반인 포함)은 절대 고르지 마라. 게임·만화 캐릭터 그림은 괜찮다. "
    '반드시 JSON 하나만 답해라: {{"index": 0부터 시작하는 번호 또는 -1}}'
)


async def _pick_candidate(query: str, thumbs: list[str]) -> int:
    content: list[dict] = [{"type": "text", "text": _PICK_PROMPT.format(n=len(thumbs), query=query)}]
    for b64 in thumbs:
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    try:
        resp = await light_llm.ainvoke([HumanMessage(content=content)])
        from app.llm_factory import model_name
        from app.services.usage_service import record_message_usage

        record_message_usage(resp, "vision", model_name(settings.light_model))
        text = resp.content if isinstance(resp.content, str) else str(resp.content)
        m = re.search(r"\{.*?\}", text, re.S)
        idx = int(json.loads(m.group(0)).get("index", -1)) if m else -1
        return idx if 0 <= idx < len(thumbs) else -1
    except Exception as e:
        logger.warning("reference pick failed for %s: %s", query, e)
        return -1


async def _naver_image_links(query: str) -> list[str]:
    if not (settings.naver_client_id and settings.naver_client_secret):
        return []
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.get(
                "https://openapi.naver.com/v1/search/image",
                params={"query": query, "display": 10, "sort": "sim", "filter": "large"},
                headers={
                    "X-Naver-Client-Id": settings.naver_client_id,
                    "X-Naver-Client-Secret": settings.naver_client_secret,
                },
            )
        if res.status_code != 200:
            logger.warning("naver image search status=%s", res.status_code)
            return []
        return [i["link"] for i in res.json().get("items", []) if i.get("link")]
    except Exception as e:
        logger.warning("naver image search failed: %s", e)
        return []


async def search_ref(query: str) -> Reference | None:
    from app.services.image_service import download_reference

    query = query.strip()
    if not query:
        return None
    links = await _naver_image_links(query)
    if not links:
        return None
    got = await asyncio.gather(*(download_reference(u) for u in links[: SEARCH_CANDIDATES + 2]))
    cands: list[tuple[bytes, str, str]] = []
    for item in got:
        if not item:
            continue
        thumb = _thumb_b64(item[0])
        if thumb:
            cands.append((item[0], item[1], thumb))
        if len(cands) >= SEARCH_CANDIDATES:
            break
    if not cands:
        return None
    idx = await _pick_candidate(query, [c[2] for c in cands])
    if idx < 0:
        logger.info("reference search for %r: no candidate accepted", query)
        return None
    raw, mime, _ = cands[idx]
    return Reference(raw=raw, mime=mime, label=f"what '{query}' looks like", source=f"{query} 검색 이미지")


# ------------------------------------------------------------------- gather

async def gather_refs(
    maple_characters: list[str] | None, queries: list[str] | None, attached: Reference | None = None
) -> tuple[list[Reference], list[str]]:
    """References in priority order (attached, MapleStory, search), at most MAX_REFS,
    plus the names that could not be found."""
    names = [n for n in dict.fromkeys(maple_characters or []) if n.strip()]
    qs = [q for q in dict.fromkeys(queries or []) if q.strip() and q not in names]
    tasks = [maple_character_ref(n) for n in names] + [search_ref(q) for q in qs]
    found = await asyncio.gather(*tasks) if tasks else []
    refs = [attached] if attached else []
    missing = []
    for want, ref in zip(names + qs, found):
        if ref:
            refs.append(ref)
        else:
            missing.append(want)
    return refs[:MAX_REFS], missing


def reference_prompt(prompt: str, refs: list[Reference]) -> str:
    """Tell the image model what each attached reference is for."""
    if not refs:
        return prompt
    lines = [f"Reference image {i + 1}: {r.label}." for i, r in enumerate(refs)]
    return "\n".join(lines) + "\n\nDraw this: " + prompt
