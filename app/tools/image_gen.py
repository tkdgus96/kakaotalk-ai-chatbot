from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.config import settings
from app.dependencies import logger
from app.services import image_refs
from app.services.image_service import (
    BLOCKED_REPLY,
    collect_generated_image,
    download_reference,
    generate_image_b64,
    generate_image_ref_b64,
    get_recent_room_image,
    is_prompt_flagged,
)


@tool
async def generate_image(
    prompt: str,
    config: RunnableConfig,
    use_reference: bool = False,
    maple_characters: list[str] | None = None,
    reference_queries: list[str] | None = None,
) -> str:
    """사용자가 그림/사진/이미지를 새로 '그려줘/생성해줘/만들어줘'라고 요청할 때 호출한다.
    실제로 존재하는 사진 검색이 아니라 **생성(create)** 요청일 때만 쓴다.

    prompt: 그릴 장면을 구체적으로 묘사한 문구. 사용자의 표현을 살리되 필요하면 화풍/구도를 보강한다.
    use_reference: 사용자가 "이 사진/이 아이템/이거 보고 그려줘"처럼 **방금 올라온 이미지를 참고**해서
            그려달라고 하면 true.
    maple_characters: 그림에 나오는 **메이플스토리 캐릭터 닉네임**(예: ["온반"]). 넥슨 API에서 그 캐릭터의
            실제 모습을 받아 참고한다. 닉네임이 확실할 때만 넣는다.
    reference_queries: 모델이 생김새를 모를 만한 **특정 대상**의 이미지 검색어(최대 2개).
            예: 게임 보스·몬스터·아이템("검은마법사 메이플스토리"), 특정 음식("곱창"), 특정 건물·장소.
            고양이·바다·라면처럼 흔한 대상이면 비워 둔다. **실존 인물(연예인, 일반인)은 절대 넣지 않는다.**

    참고 이미지가 있으면 유료 모델로 그 생김새를 따라 그린다. 이미지는 이 도구가 방으로 직접 전송한다.
    호출 후에는 짧은 코멘트만 답하면 된다."""
    room_id = int((config or {}).get("configurable", {}).get("room_id", settings.playground_room_id))
    if await is_prompt_flagged(prompt):
        logger.info("generate_image room_id=%s blocked by moderation", room_id)
        return f"{BLOCKED_REPLY} (이 문장을 그대로 사용자에게 전해줘. 다시 시도하라고 하지 마.)"

    attached = None
    ref_url = get_recent_room_image(room_id) if use_reference else None
    if ref_url:
        got = await download_reference(ref_url)
        if got:
            attached = image_refs.Reference(got[0], got[1], "the image the user attached", "첨부 이미지")
    refs, missing = await image_refs.gather_refs(maple_characters, (reference_queries or [])[:2], attached)

    b64 = await generate_image_ref_b64(image_refs.reference_prompt(prompt, refs),
                                       [(r.raw, r.mime) for r in refs]) if refs else None
    used = [r.source for r in refs] if b64 else []
    if not b64:
        # No reference, or the reference path failed or hit the daily cap: draw from text alone.
        b64 = await generate_image_b64(prompt)
    logger.info("generate_image room_id=%s refs=%s used=%s missing=%s ok=%s",
                room_id, [r.source for r in refs], bool(used), missing, bool(b64))
    if not b64:
        return "이미지 생성에 실패했어. 잠시 후 다시 시도해줘."
    collect_generated_image(room_id, b64)

    notes = []
    if used:
        notes.append(f"참고한 이미지: {', '.join(used)}")
    elif refs:
        notes.append("참고 이미지를 반영하지 못하고 글로만 그렸어")
    if use_reference and not ref_url:
        notes.append("첨부 이미지가 없거나 오래돼서 참고하지 못했어")
    elif use_reference and not attached:
        notes.append("첨부 이미지를 읽지 못했어")
    if missing:
        notes.append(f"찾지 못한 참고 대상: {', '.join(missing)}")
    tail = (" (" + " / ".join(notes) + ". 이 내용을 사용자에게 짧게 알려줘.)") if notes else ""
    return f"'{prompt}' 이미지를 생성해서 방에 전송했어.{tail}"
