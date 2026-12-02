"""Show what 온반봇 looks like.

The bot's character is 온반, a MapleStory Wind Breaker (white twin tails, pink
bunny ears, pink-and-white outfit). The illustration is the website artwork in
app/assets/site; the in-game look comes live from the Nexon API.
"""

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from app.config import settings
from app.dependencies import logger
from app.services.image_service import _to_send_jpeg_b64, collect_generated_image

BOT_CHARACTER = "온반"
_ILLUSTRATION = "hero.png"


@tool
async def show_bot_picture(config: RunnableConfig, in_game: bool = False) -> str:
    """사용자가 **온반봇 자신의 모습**을 보고 싶어 할 때 호출한다.
    예: "너 어떻게 생겼어?", "네 사진/프로필/캐릭터 보여줘", "온반봇 이미지 보여줘".
    다른 그림을 새로 그려 달라는 요청에는 쓰지 말고 generate_image를 쓴다.

    in_game: "게임 속 모습", "메이플에서 실제 캐릭터"처럼 메이플스토리 안의 실제 모습을 원하면 true.
             기본(false)은 홈페이지에 쓰는 온반봇 일러스트를 보낸다.

    이미지는 이 도구가 방으로 직접 전송한다. 호출 후에는 짧은 한두 줄만 답한다."""
    room_id = int((config or {}).get("configurable", {}).get("room_id", settings.playground_room_id))
    b64 = None
    if in_game:
        from app.services.image_refs import maple_character_ref

        ref = await maple_character_ref(BOT_CHARACTER)
        if ref:
            b64 = _to_send_jpeg_b64(ref.raw)
    if not b64:
        from app.services.site import image_path

        path = image_path(_ILLUSTRATION)
        if path:
            b64 = _to_send_jpeg_b64(path.read_bytes())
            in_game = False
    logger.info("show_bot_picture room_id=%s in_game=%s ok=%s", room_id, in_game, bool(b64))
    if not b64:
        return "지금은 내 사진을 불러오지 못했어. 홈페이지 https://onbanbot.com 에서 볼 수 있다고 안내해."
    collect_generated_image(room_id, b64)
    if in_game:
        return "메이플스토리 안의 실제 온반 캐릭터 이미지를 방에 보냈어 (넥슨 API 기준 현재 모습)."
    return ("온반봇 일러스트를 방에 보냈어. 메이플스토리 캐릭터 '온반'을 바탕으로 그린 모습이고, "
            "게임 속 실제 모습도 보여줄 수 있다고 한 줄 덧붙여도 돼.")
