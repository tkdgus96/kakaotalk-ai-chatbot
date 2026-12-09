"""Image send/receive for the Iris bridge.

Receive: KakaoTalk photo messages arrive via Iris with a signed CDN `url`
(no decryption needed). We cache the most recent photo per room. Whether a
following message wants that image described or used as a drawing reference is
judged by the LLM, which calls the `analyze_image` / `generate_image` tools —
this module just provides the primitives (describe/generate/cache).

Send: `!그림 <프롬프트>` generates an image; `!이미지/!짤 <검색어>` fetches a web
image (Naver image search). Both return base64 for Iris /reply.
"""

from __future__ import annotations

import base64
import io
import re
import time

import httpx
from langchain_core.messages import HumanMessage
from openai import AsyncOpenAI

from app.llm_factory import text_of
from app.config import settings
from app.dependencies import light_llm, llm, logger

IMAGE_COMMANDS = {"!그림", "!이미지", "!짤"}
_RECENT_IMAGE_TTL = 30 * 60  # 30 min

# room_id -> {"url": str, "ts": float}
_recent_image: dict[int, dict] = {}

# Collector for images the LLM `generate_image` tool produces, keyed by room so
# it survives langgraph's execution context (contextvars don't propagate there).
# handle_chat starts/takes; the tool collects using room_id injected via config.
_generated_by_room: dict[int, list[str]] = {}


def start_image_collection(room_id: int) -> None:
    _generated_by_room[room_id] = []


def collect_generated_image(room_id: int, b64: str) -> None:
    if b64:
        _generated_by_room.setdefault(room_id, []).append(b64)


def take_generated_images(room_id: int) -> list[str]:
    return _generated_by_room.pop(room_id, [])


def remember_room_image(room_id: int, url: str) -> None:
    if url:
        _recent_image[room_id] = {"url": url, "ts": time.time()}


def get_recent_room_image(room_id: int) -> str | None:
    rec = _recent_image.get(room_id)
    if not rec:
        return None
    if time.time() - rec["ts"] > _RECENT_IMAGE_TTL:
        return None
    return rec["url"]


async def _download_bytes(url: str, timeout: float = 20.0) -> tuple[bytes, str] | None:
    """Download a URL and return (bytes, mime). None on failure."""
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            res = await client.get(url, headers={"User-Agent": "Mozilla/5.0 (onban-bot)"})
        if res.status_code != 200 or not res.content:
            logger.warning("image download failed status=%s url=%.80s", res.status_code, url)
            return None
        return res.content, res.headers.get("content-type", "image/jpeg").split(";")[0]
    except Exception as e:
        logger.warning("image download error url=%.80s err=%s", url, e)
        return None


async def _download_b64(url: str, timeout: float = 20.0) -> tuple[str, str] | None:
    """Download a URL and return (base64, mime) — used for vision input."""
    got = await _download_bytes(url, timeout)
    if not got:
        return None
    raw, mime = got
    return base64.b64encode(raw).decode(), mime


def _to_send_jpeg_b64(raw: bytes, max_dim: int = 1280, quality: int = 85,
                      strict: bool = False) -> str | None:
    """Re-encode to a reasonably sized JPEG for reliable KakaoTalk delivery.
    Large PNGs (gpt-image) / news photos can silently fail to send otherwise.
    Falls back to raw base64 if Pillow can't decode it, or returns None with
    strict=True (web search results: the link may answer with an HTML page)."""
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(raw)).convert("RGB")
        im.thumbnail((max_dim, max_dim))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality)
        return base64.b64encode(buf.getvalue()).decode()
    except Exception as e:
        if strict:
            logger.info("not an image, skipped: %s", e)
            return None
        logger.warning("image compress failed, sending raw: %s", e)
        return base64.b64encode(raw).decode()


async def describe_image(url: str, question: str) -> str | None:
    """Download the image and ask the chat model (vision) about it."""
    got = await _download_b64(url)
    if not got:
        return None
    b64, mime = got
    prompt = question.strip() or "이 사진에 뭐가 보이는지 한국어로 자연스럽게 설명해줘."
    try:
        resp = await llm.ainvoke(
            [
                HumanMessage(
                    content=[
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                    ]
                )
            ],
            config={"metadata": {"usage_kind": "vision"}},
        )
        return text_of(resp)
    except Exception as e:
        logger.warning("vision describe failed: %s", e)
        return None


# Categories that block a generation prompt. Plain "violence" and "harassment"
# are left out on purpose: game scenes ("검은마법사와 싸우는 캐릭터") score 0.2-0.4
# on violence and got blocked at random. The OpenAI image models run their own
# safety check on top of this one.
BLOCKED_CATEGORIES = {
    "sexual", "sexual/minors", "self-harm", "self-harm/intent", "self-harm/instructions",
    "violence/graphic", "hate", "hate/threatening", "harassment/threatening", "illicit/violent",
}
_flag_cache: dict[str, bool] = {}


async def is_prompt_flagged(prompt: str) -> bool:
    """True if OpenAI moderation puts the prompt in a BLOCKED_CATEGORIES category."""
    if not settings.openai_api_key:
        return False
    if prompt in _flag_cache:
        return _flag_cache[prompt]
    try:
        client = AsyncOpenAI(api_key=settings.openai_api_key)
        res = await client.moderations.create(model="omni-moderation-latest", input=prompt)
        if not res.results:
            return False
        cats = res.results[0].categories.model_dump(by_alias=True)
        hits = sorted(k for k, v in cats.items() if v and k in BLOCKED_CATEGORIES)
        if hits:
            logger.info("image prompt blocked: %s", ",".join(hits))
        if len(_flag_cache) > 200:
            _flag_cache.clear()
        _flag_cache[prompt] = bool(hits)
        return bool(hits)
    except Exception as e:
        logger.warning("moderation check failed (allowing): %s", e)
        return False


BLOCKED_REPLY = "이 내용은 안전 정책 때문에 그릴 수 없어. 표현을 조금 바꿔서 다시 부탁해줘."


def paid_allowed() -> bool:
    """OpenAI image calls are allowed: key present and the bot-wide daily cap not reached."""
    if not settings.openai_api_key:
        return False
    from app.services.usage_service import paid_images_today

    return paid_images_today() < settings.image_paid_daily_limit


async def download_reference(url: str) -> tuple[bytes, str] | None:
    return await _download_bytes(url)


async def generate_image_ref_b64(prompt: str, refs: list[tuple[bytes, str]]) -> str | None:
    """Generate an image that follows one or more reference images (an attached
    photo, a MapleStory character sprite, a searched picture of a boss ...).
    Provider = settings.image_ref_provider (openai | gemini). Always paid, so
    it respects the bot-wide daily cap; returns None when refused or failed."""
    if not refs or await is_prompt_flagged(prompt):
        return None
    if not paid_allowed():
        logger.info("ref image skipped: paid daily cap reached")
        return None
    if settings.image_ref_provider == "gemini" and settings.gemini_api_key:
        b64 = await _gen_gemini_ref_b64(prompt, refs[0][0], refs[0][1])
        if b64:
            return b64
        logger.info("gemini ref gen failed; falling back to openai")
    return await _gen_openai_ref_b64(prompt, [raw for raw, _ in refs])


def _png_file(raw: bytes, name: str) -> io.BytesIO:
    from PIL import Image

    buf = io.BytesIO()
    im = Image.open(io.BytesIO(raw))
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        im = Image.alpha_composite(bg, im)
    im.convert("RGB").save(buf, format="PNG")
    buf.seek(0)
    buf.name = name
    return buf


async def _gen_openai_ref_b64(prompt: str, raws: list[bytes]) -> str | None:
    if not settings.openai_api_key:
        return None
    try:
        files = [_png_file(raw, f"reference{i}.png") for i, raw in enumerate(raws[:4])]
        client = AsyncOpenAI(api_key=settings.openai_api_key)
        res = await client.images.edit(
            model=settings.image_gen_ref_model, image=files if len(files) > 1 else files[0],
            prompt=prompt, size="1024x1024", quality=settings.image_quality, n=1,
        )
        from app.services.usage_service import record_image_usage

        record_image_usage(settings.image_gen_ref_model, quality=settings.image_quality, refs=len(files))
        item = res.data[0]
        b64 = getattr(item, "b64_json", None)
        if b64:
            return _to_send_jpeg_b64(base64.b64decode(b64))
        url = getattr(item, "url", None)
        if url:
            g = await _download_bytes(url)
            if g:
                return _to_send_jpeg_b64(g[0])
        return None
    except Exception as e:
        logger.warning("openai ref image generate failed: %s", e)
        return None


async def _gen_gemini_ref_b64(prompt: str, raw: bytes, mime: str) -> str | None:
    """Gemini 2.5 Flash Image (image-input edit) via the Generative Language
    REST API. Returns the first inline image part as a compressed JPEG b64."""
    if not settings.gemini_api_key:
        return None
    try:
        from PIL import Image

        # Normalize to a mime Gemini reliably accepts.
        buf = io.BytesIO()
        Image.open(io.BytesIO(raw)).convert("RGB").save(buf, format="PNG")
        ref_b64 = base64.b64encode(buf.getvalue()).decode()

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{settings.gemini_image_model}:generateContent"
        )
        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {"inlineData": {"mimeType": "image/png", "data": ref_b64}},
                    ]
                }
            ],
            "generationConfig": {"responseModalities": ["IMAGE"]},
        }
        async with httpx.AsyncClient(timeout=90.0) as client:
            res = await client.post(
                url,
                params={"key": settings.gemini_api_key},
                json=payload,
                headers={"Content-Type": "application/json"},
            )
        if res.status_code != 200:
            logger.warning("gemini ref gen status=%s body=%.200s", res.status_code, res.text)
            return None
        data = res.json()
        from app.services.usage_service import record_image_usage

        record_image_usage(settings.gemini_image_model)
        for cand in data.get("candidates", []):
            for part in cand.get("content", {}).get("parts", []):
                inline = part.get("inlineData") or part.get("inline_data")
                if inline and inline.get("data"):
                    return _to_send_jpeg_b64(base64.b64decode(inline["data"]))
        logger.warning("gemini ref gen: no image part in response")
        return None
    except Exception as e:
        logger.warning("gemini ref image generate failed: %s", e)
        return None


async def generate_image_b64(prompt: str) -> str | None:
    """Plain text -> image. Provider = settings.image_gen_provider (openai |
    pollinations). OpenAI (gpt-image-2, IMAGE_QUALITY) is used while the bot-wide
    daily cap allows it; Pollinations (free, lower quality) is the fallback."""
    if await is_prompt_flagged(prompt):
        logger.info("image prompt blocked by moderation")
        return None
    order = ["openai", "pollinations"] if settings.image_gen_provider == "openai" else ["pollinations", "openai"]
    for provider in order:
        if provider == "openai":
            if not paid_allowed():
                continue
            b64 = await _gen_openai_b64(prompt)
        else:
            b64 = await _gen_pollinations_b64(await _english_image_prompt(prompt))
        if b64:
            return b64
        logger.info("%s image gen failed; trying the next provider", provider)
    return None


_HANGUL_RE = re.compile(r"[\u3131-\u318e\uac00-\ud7a3]")

_TRANSLATE_PROMPT = (
    "Rewrite the following image request as one English prompt for a text-to-image model. "
    "Describe the subject concretely (what it is and what it looks like), because the model does not "
    "know Korean words or Korean proper nouns; e.g. '곱창' -> 'Korean grilled beef intestines (gopchang) "
    "sizzling on a grill pan'. Keep any style or composition the user asked for. If the request asks for "
    "a photo, make it a realistic photo. Do not add people unless the request mentions them. "
    "Output the prompt only.\n\nRequest: "
)


async def _english_image_prompt(prompt: str) -> str:
    """Pollinations (FLUX) ignores Korean text and draws something unrelated,
    so a prompt containing Hangul is rewritten in English first. On failure the
    original prompt is used."""
    if not _HANGUL_RE.search(prompt):
        return prompt
    try:
        res = await light_llm.ainvoke([HumanMessage(content=_TRANSLATE_PROMPT + prompt)])
        text = text_of(res)
        text = text.strip().strip('"')
        if text and not _HANGUL_RE.search(text):
            logger.info("image prompt translated: %r -> %r", prompt, text)
            return text
        logger.warning("image prompt translation unusable: %r", text[:120])
    except Exception as e:
        logger.warning("image prompt translation failed: %s", e)
    return prompt


async def _gen_pollinations_b64(prompt: str) -> str | None:
    """Free image generation via Pollinations.ai (FLUX-based, no API key)."""
    try:
        from urllib.parse import quote

        url = f"https://image.pollinations.ai/prompt/{quote(prompt)}"
        async with httpx.AsyncClient(timeout=90.0, follow_redirects=True) as client:
            res = await client.get(
                url,
                params={"width": 1024, "height": 1024, "nologo": "true", "model": "flux"},
                headers={"User-Agent": "Mozilla/5.0 (onban-bot)"},
            )
        if res.status_code != 200 or not res.content:
            logger.warning("pollinations status=%s len=%s", res.status_code, len(res.content or b""))
            return None
        if not res.headers.get("content-type", "").startswith("image"):
            logger.warning("pollinations non-image response: %.120s", res.text)
            return None
        from app.services.usage_service import record_image_usage

        record_image_usage("pollinations")
        return _to_send_jpeg_b64(res.content)
    except Exception as e:
        logger.warning("pollinations generate failed: %s", e)
        return None


async def _gen_openai_b64(prompt: str) -> str | None:
    if not settings.openai_api_key:
        return None
    # NOTE: `response_format` is omitted (this account's images API rejects it).
    # gpt-image-1 returns b64_json; other models may return a url (downloaded).
    try:
        client = AsyncOpenAI(api_key=settings.openai_api_key)
        res = await client.images.generate(
            model=settings.image_gen_model, prompt=prompt, size="1024x1024",
            quality=settings.image_quality, n=1,
        )
        item = res.data[0]
        from app.services.usage_service import record_image_usage

        record_image_usage(settings.image_gen_model, quality=settings.image_quality)
        b64 = getattr(item, "b64_json", None)
        if b64:
            return _to_send_jpeg_b64(base64.b64decode(b64))
        url = getattr(item, "url", None)
        if url:
            got = await _download_bytes(url)
            if got:
                return _to_send_jpeg_b64(got[0])
        return None
    except Exception as e:
        logger.warning("image generate failed: %s", e)
        return None


async def search_web_image_b64(query: str) -> str | None:
    if not (settings.naver_client_id and settings.naver_client_secret):
        return None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.get(
                "https://openapi.naver.com/v1/search/image",
                params={"query": query, "display": 5, "sort": "sim"},
                headers={
                    "X-Naver-Client-Id": settings.naver_client_id,
                    "X-Naver-Client-Secret": settings.naver_client_secret,
                },
            )
        if res.status_code != 200:
            logger.warning("naver image search status=%s", res.status_code)
            return None
        for item in res.json().get("items", []):
            link = item.get("link")
            if not link:
                continue
            got = await _download_bytes(link)
            # A link that redirects to a login or HTML page sent as-is showed up as
            # an empty image in KakaoTalk (2026-12-09); try the next result instead.
            b64 = _to_send_jpeg_b64(got[0], strict=True) if got else None
            if b64:
                return b64
        return None
    except Exception as e:
        logger.warning("naver image search failed: %s", e)
        return None


async def handle_image_command(name: str, args: list[str]) -> tuple[str, list[str]] | None:
    """Returns (text, [b64 images]) for image-send commands, or None if not one."""
    query = " ".join(args).strip()
    if name == "!그림":
        if not query:
            return ("사용법: !그림 [설명]  예) !그림 노을 지는 바다 픽셀아트", [])
        if await is_prompt_flagged(query):
            return (BLOCKED_REPLY, [])
        b64 = await generate_image_b64(query)
        if not b64:
            return ("이미지 생성에 실패했어. 잠시 후 다시 시도해줘.", [])
        return (f"🎨 '{query}' 그려봤어", [b64])
    if name in ("!이미지", "!짤"):
        if not query:
            return ("사용법: !이미지 [검색어]  예) !이미지 손흥민", [])
        b64 = await search_web_image_b64(query)
        if not b64:
            return (f"'{query}' 이미지를 찾지 못했어.", [])
        return (f"'{query}' 검색 이미지야", [b64])
    return None
