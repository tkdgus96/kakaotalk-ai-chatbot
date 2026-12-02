import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.prompts import get_system_prompt
from app.services import image_refs, image_service
from app.tools import bot_profile

CONFIG = {"configurable": {"room_id": 8}}


def run(**kw):
    return asyncio.run(bot_profile.show_bot_picture.ainvoke(kw, config=CONFIG))


class BotProfileTests(unittest.TestCase):
    def setUp(self):
        image_service._generated_by_room.clear()

    def test_illustration_is_sent(self):
        out = run()
        self.assertIn("일러스트", out)
        self.assertEqual(len(image_service._generated_by_room[8]), 1)

    def test_in_game_uses_the_nexon_sprite(self):
        from tests.test_image_gen_tool import png

        ref = image_refs.Reference(png(), "image/png", "x", "y")
        with patch.object(image_refs, "maple_character_ref", AsyncMock(return_value=ref)) as get:
            out = run(in_game=True)
        get.assert_awaited_once_with("온반")
        self.assertIn("실제 온반", out)

    def test_in_game_falls_back_to_the_illustration(self):
        with patch.object(image_refs, "maple_character_ref", AsyncMock(return_value=None)):
            out = run(in_game=True)
        self.assertIn("일러스트", out)

    def test_prompt_has_the_identity(self):
        for variant in ("default", "formal", "playful"):
            prompt = get_system_prompt(variant)
            self.assertIn('너는 "온반봇"이야', prompt)
            self.assertIn("show_bot_picture", prompt)
