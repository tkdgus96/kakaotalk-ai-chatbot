"""Suggest Block Stack when someone in the room says they are bored.

Plain messages (no "!") such as "아 심심하다" get a one-line suggestion with the
game link, by chance (SUGGEST_CHANCE) and at most once per room per COOLDOWN.
No LLM is called. A room can turn it off with `!게임추천 끄기`; `!블록스택`
shows what the game is. `!` questions are handled by the LLM, which knows the
game from the system prompt (app/game_info.py).
"""

from __future__ import annotations

import random
import re
import time

from app.game_info import GAME_NAME_KO, GAME_URL, info_text
from app.services.room_features import is_enabled, set_feature

SUGGEST_CHANCE = 0.3
COOLDOWN = 12 * 3600
MAX_LEN = 40              # long messages that merely contain "심심" are not a request
FEATURE_OFF = "game_suggest_off"
GAME_COMMANDS = {"!블록스택", "!게임추천"}

_BORED = re.compile(
    r"심심|지루|따분|할\s*(게|거|것)\s*(없|업)|놀\s*거리|뭐\s*하고\s*놀|"
    r"(게임|겜)\s*(추천|뭐\s*하지|할\s*거)|할\s*만한\s*(게임|겜)"
)
_TEMPLATES = (
    "심심하면 {name} 한 판 어때? 링크 열면 바로 대전이고 봇이랑도 할 수 있어 👉 {url}",
    "할 거 없으면 블록 퍼즐 대전 해볼래? 링크 하나로 2~6명이 바로 붙을 수 있어 👉 {url}",
    "혼자면 {name} 연습실이나 봇 대전도 있어. 40줄 기록 한번 재 봐 👉 {url}",
)

_last_suggest: dict[int, float] = {}


def is_bored(text: str) -> bool:
    text = (text or "").strip()
    return 0 < len(text) <= MAX_LEN and bool(_BORED.search(text))


def maybe_suggest(room_id: int, text: str, rng: random.Random | None = None) -> str | None:
    if not is_bored(text) or is_enabled(room_id, FEATURE_OFF):
        return None
    now = time.monotonic()
    if now - _last_suggest.get(room_id, -COOLDOWN) < COOLDOWN:
        return None
    rng = rng or random
    if rng.random() >= SUGGEST_CHANCE:
        return None
    _last_suggest[room_id] = now
    return rng.choice(_TEMPLATES).format(name=GAME_NAME_KO, url=GAME_URL)


def handle_game_command(room_id: int, name: str, args: list[str]) -> str | None:
    if name not in GAME_COMMANDS:
        return None
    if name == "!블록스택":
        return info_text()
    arg = args[0] if args else ""
    if arg in ("끄기", "꺼", "off"):
        set_feature(room_id, FEATURE_OFF, True)
        return "심심하다는 말에 게임을 권하는 걸 이 방에서는 껐어."
    if arg in ("켜기", "켜", "on"):
        set_feature(room_id, FEATURE_OFF, False)
        return "심심하다는 말이 나오면 가끔 게임을 권할게 (같은 방에는 12시간에 한 번까지)."
    state = "꺼짐" if is_enabled(room_id, FEATURE_OFF) else "켜짐"
    return f"게임 추천: {state}\n!게임추천 끄기 / !게임추천 켜기 · 게임 소개는 !블록스택"
