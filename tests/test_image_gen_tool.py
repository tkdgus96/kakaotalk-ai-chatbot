import asyncio
import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services import image_refs, image_service
from app.tools import image_gen

CONFIG = {"configurable": {"room_id": 5}}


def run(**kw):
    args = {"prompt": "짜핏 메이플 캐릭터", **kw}
    return asyncio.run(image_gen.generate_image.ainvoke(args, config=CONFIG))


def png(size=(300, 300), box=(120, 100, 180, 200)):
    from PIL import Image

    im = Image.new("RGBA", size, (0, 0, 0, 0))
    im.paste((10, 20, 200, 255), box)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def ref(source="x"):
    return image_refs.Reference(b"raw", "image/png", "label", source)


class GenerateImageToolTests(unittest.TestCase):
    def setUp(self):
        image_service._generated_by_room.clear()
        for target, value in (("is_prompt_flagged", AsyncMock(return_value=False)),
                              ("download_reference", AsyncMock(return_value=(b"img", "image/jpeg")))):
            p = patch.object(image_gen, target, value)
            p.start()
            self.addCleanup(p.stop)

    def test_blocked_prompt_gets_a_clear_reply(self):
        with patch.object(image_gen, "is_prompt_flagged", AsyncMock(return_value=True)), \
                patch.object(image_gen, "generate_image_b64", AsyncMock(return_value="PLAIN")) as plain:
            out = run()
        self.assertIn("안전 정책", out)
        plain.assert_not_called()

    def test_attached_reference_success(self):
        with patch.object(image_gen, "get_recent_room_image", return_value="https://cdn/x.jpg"), \
                patch.object(image_gen, "generate_image_ref_b64", AsyncMock(return_value="REF")) as gen_ref, \
                patch.object(image_gen, "generate_image_b64", AsyncMock(return_value="PLAIN")) as plain:
            out = run(use_reference=True)
        self.assertIn("참고한 이미지: 첨부 이미지", out)
        self.assertEqual(len(gen_ref.call_args.args[1]), 1)
        plain.assert_not_called()

    def test_maple_and_search_refs_are_combined(self):
        refs = ([ref("온반 넥슨 캐릭터 이미지"), ref("검은마법사 검색 이미지")], ["없는캐릭"])
        with patch.object(image_refs, "gather_refs", AsyncMock(return_value=refs)) as gather, \
                patch.object(image_gen, "generate_image_ref_b64", AsyncMock(return_value="REF")) as gen_ref:
            out = run(maple_characters=["온반", "없는캐릭"], reference_queries=["검은마법사", "a", "b"])
        self.assertEqual(gather.call_args.args[1], ["검은마법사", "a"])  # at most two searches
        self.assertIn("Reference image 2", gen_ref.call_args.args[0])
        self.assertIn("검은마법사 검색 이미지", out)
        self.assertIn("찾지 못한 참고 대상: 없는캐릭", out)

    def test_reference_failure_falls_back_to_text_only(self):
        with patch.object(image_gen, "get_recent_room_image", return_value="https://cdn/x.jpg"), \
                patch.object(image_gen, "generate_image_ref_b64", AsyncMock(return_value=None)), \
                patch.object(image_gen, "generate_image_b64", AsyncMock(return_value="PLAIN")):
            out = run(use_reference=True)
        self.assertIn("반영하지 못하고", out)
        self.assertEqual(image_service._generated_by_room[5], ["PLAIN"])

    def test_missing_attachment_is_reported(self):
        with patch.object(image_gen, "get_recent_room_image", return_value=None), \
                patch.object(image_gen, "generate_image_b64", AsyncMock(return_value="PLAIN")):
            out = run(use_reference=True)
        self.assertIn("없거나 오래돼서", out)

    def test_total_failure(self):
        with patch.object(image_gen, "generate_image_b64", AsyncMock(return_value=None)):
            self.assertIn("실패", run())


class ImageRefsTests(unittest.TestCase):
    def test_sprite_is_cropped_and_enlarged(self):
        from PIL import Image

        out = Image.open(io.BytesIO(image_refs._enlarge_sprite(png())))
        self.assertEqual(out.size, (60 * 3 + 80, 100 * 3 + 80))
        self.assertEqual(out.getpixel((0, 0)), (255, 255, 255))

    def test_reference_prompt(self):
        text = image_refs.reference_prompt("싸우는 장면", [ref(), ref()])
        self.assertTrue(text.startswith("Reference image 1: label."))
        self.assertTrue(text.endswith("Draw this: 싸우는 장면"))
        self.assertEqual(image_refs.reference_prompt("p", []), "p")

    def test_search_picks_the_verified_candidate(self):
        big = png(size=(400, 400), box=(0, 0, 400, 400))
        with patch.object(image_refs, "_naver_image_links", AsyncMock(return_value=["a", "b", "c"])), \
                patch.object(image_service, "download_reference",
                             AsyncMock(side_effect=[(b"tiny", "image/png"), (big, "image/png"), (big, "image/jpeg")])), \
                patch.object(image_refs, "_pick_candidate", AsyncMock(return_value=1)) as pick:
            got = asyncio.run(image_refs.search_ref("검은마법사"))
        self.assertEqual(len(pick.call_args.args[1]), 2)  # the undecodable one was dropped
        self.assertEqual(got.mime, "image/jpeg")
        self.assertEqual(got.source, "검은마법사 검색 이미지")

    def test_search_rejected_by_vision(self):
        big = png(size=(400, 400), box=(0, 0, 400, 400))
        with patch.object(image_refs, "_naver_image_links", AsyncMock(return_value=["a"])), \
                patch.object(image_service, "download_reference", AsyncMock(return_value=(big, "image/png"))), \
                patch.object(image_refs, "_pick_candidate", AsyncMock(return_value=-1)):
            self.assertIsNone(asyncio.run(image_refs.search_ref("연예인")))

    def test_gather_keeps_priority_and_limit(self):
        with patch.object(image_refs, "maple_character_ref", AsyncMock(side_effect=lambda n: ref(n) if n != "x" else None)), \
                patch.object(image_refs, "search_ref", AsyncMock(side_effect=lambda q: ref(q))):
            refs, missing = asyncio.run(image_refs.gather_refs(["온반", "x"], ["보스", "아이템"], ref("첨부")))
        self.assertEqual([r.source for r in refs], ["첨부", "온반", "보스"])
        self.assertEqual(missing, ["x"])


class PaidCapTests(unittest.TestCase):
    def gen(self, paid_ok):
        with patch.object(image_service, "is_prompt_flagged", AsyncMock(return_value=False)), \
                patch.object(image_service, "paid_allowed", return_value=paid_ok), \
                patch.object(image_service.settings, "image_gen_provider", "openai"), \
                patch.object(image_service, "_gen_openai_b64", AsyncMock(return_value="OPENAI")) as oa, \
                patch.object(image_service, "_english_image_prompt", AsyncMock(side_effect=lambda p: p)), \
                patch.object(image_service, "_gen_pollinations_b64", AsyncMock(return_value="POLL")):
            return asyncio.run(image_service.generate_image_b64("고양이")), oa

    def test_openai_first_then_pollinations_past_the_cap(self):
        self.assertEqual(self.gen(True)[0], "OPENAI")
        out, oa = self.gen(False)
        self.assertEqual(out, "POLL")
        oa.assert_not_called()

    def test_reference_generation_respects_the_cap(self):
        with patch.object(image_service, "is_prompt_flagged", AsyncMock(return_value=False)), \
                patch.object(image_service, "paid_allowed", return_value=False), \
                patch.object(image_service, "_gen_openai_ref_b64", AsyncMock(return_value="X")) as oa:
            self.assertIsNone(asyncio.run(image_service.generate_image_ref_b64("p", [(b"r", "image/png")])))
        oa.assert_not_called()


class ModerationCategoryTests(unittest.TestCase):
    def check(self, **cats):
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
