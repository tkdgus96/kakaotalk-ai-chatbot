import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.services import image_service
from app.tools import image_gen

CONFIG = {"configurable": {"room_id": 5}}


def run(**kw):
    args = {"prompt": "짜핏 메이플 캐릭터", **kw}
    return asyncio.run(image_gen.generate_image.ainvoke(args, config=CONFIG))


class GenerateImageToolTests(unittest.TestCase):
    def setUp(self):
        image_gen.collect_generated_image.__globals__["_generated_by_room"].clear()
        p = patch.object(image_gen, "is_prompt_flagged", AsyncMock(return_value=False))
        p.start()
        self.addCleanup(p.stop)

    def test_blocked_prompt_gets_a_clear_reply(self):
        with patch.object(image_gen, "is_prompt_flagged", AsyncMock(return_value=True)), \
                patch.object(image_gen, "generate_image_b64", AsyncMock(return_value="PLAIN")) as plain:
            out = run()
        self.assertIn("안전 정책", out)
        plain.assert_not_called()

    def test_reference_success(self):
        with patch.object(image_gen, "get_recent_room_image", return_value="https://cdn/x.jpg"), \
                patch.object(image_gen, "generate_image_ref_b64", AsyncMock(return_value="REF")), \
                patch.object(image_gen, "generate_image_b64", AsyncMock(return_value="PLAIN")) as plain:
            out = run(use_reference=True)
        self.assertIn("참고해서", out)
        plain.assert_not_called()

    def test_reference_failure_falls_back_to_text_only(self):
        with patch.object(image_gen, "get_recent_room_image", return_value="https://cdn/x.jpg"), \
                patch.object(image_gen, "generate_image_ref_b64", AsyncMock(return_value=None)), \
                patch.object(image_gen, "generate_image_b64", AsyncMock(return_value="PLAIN")):
            out = run(use_reference=True)
        self.assertIn("읽지 못해서", out)
        self.assertEqual(image_gen.collect_generated_image.__globals__["_generated_by_room"][5], ["PLAIN"])

    def test_missing_reference_is_reported(self):
        with patch.object(image_gen, "get_recent_room_image", return_value=None), \
                patch.object(image_gen, "generate_image_b64", AsyncMock(return_value="PLAIN")):
            out = run(use_reference=True)
        self.assertIn("없거나 오래돼서", out)

    def test_total_failure(self):
        with patch.object(image_gen, "generate_image_b64", AsyncMock(return_value=None)):
            self.assertIn("실패", run())


class ModerationCategoryTests(unittest.TestCase):
    def check(self, **cats):
        from types import SimpleNamespace

        result = SimpleNamespace(categories=SimpleNamespace(model_dump=lambda by_alias=True: cats))
        client = SimpleNamespace(moderations=SimpleNamespace(
            create=AsyncMock(return_value=SimpleNamespace(results=[result]))))
        image_service._flag_cache.clear()
        with patch.object(image_service.settings, "openai_api_key", "k"), \
                patch.object(image_service, "AsyncOpenAI", return_value=client):
            return asyncio.run(image_service.is_prompt_flagged("prompt"))

    def test_game_fight_is_allowed(self):
        self.assertFalse(self.check(violence=True, harassment=False))

    def test_severe_categories_are_blocked(self):
        self.assertTrue(self.check(**{"sexual": True}))
        self.assertTrue(self.check(**{"violence/graphic": True, "violence": True}))


if __name__ == "__main__":
    unittest.main()
