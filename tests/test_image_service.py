import base64
import time
import unittest
from unittest import mock

from app.services import image_service as img
from app.services.iris_service import _extract_image_urls, parse_iris_webhook

_PHOTO_ATTACH = (
    '{"cs":"ABC","s":66345,"w":422,"h":499,"mt":"image/jpg",'
    '"url":"https://talk.kakaocdn.net/dna/x/y/z/i.jpg?credential=c&expires=1&signature=s",'
    '"thumbnailUrl":"https://talk.kakaocdn.net/dna/x/y/z/i.jpg?convert=resize"}'
)


class ExtractImageUrlTests(unittest.TestCase):
    def test_single_photo_type2(self):
        urls = _extract_image_urls(2, _PHOTO_ATTACH)
        self.assertEqual(len(urls), 1)
        self.assertTrue(urls[0].startswith("https://talk.kakaocdn.net/"))

    def test_multiphoto_imageurls_list(self):
        att = {"imageUrls": ["https://a/1.jpg", "https://a/2.jpg"]}
        self.assertEqual(_extract_image_urls(71, att), ["https://a/1.jpg", "https://a/2.jpg"])

    def test_multiphoto_thl_structure(self):
        att = {"C": {"THL": [{"TH": {"THU": "https://a/1.jpg"}}, {"TH": {"THU": "https://a/2.jpg"}}]}}
        self.assertEqual(_extract_image_urls(71, att), ["https://a/1.jpg", "https://a/2.jpg"])

    def test_non_image_returns_empty(self):
        self.assertEqual(_extract_image_urls(1, ""), [])
        self.assertEqual(_extract_image_urls(1, "not json"), [])


class ParseWebhookImageTests(unittest.TestCase):
    def test_photo_message_parses_with_image_urls(self):
        m = parse_iris_webhook(
            {"msg": "", "room": "방", "sender": "박민수", "json": {"chat_id": 7, "type": 2, "attachment": _PHOTO_ATTACH}}
        )
        self.assertIsNotNone(m)
        self.assertEqual(len(m.image_urls), 1)

    def test_empty_text_no_image_is_ignored(self):
        m = parse_iris_webhook({"msg": "", "room": "방", "sender": "박민수", "json": {"chat_id": 7, "type": 1}})
        self.assertIsNone(m)


class ImageRefAndCacheTests(unittest.TestCase):
    def tearDown(self):
        img._recent_image.clear()

    def test_recent_image_cache_and_ttl(self):
        img.remember_room_image(1, "https://a/x.jpg")
        self.assertEqual(img.get_recent_room_image(1), "https://a/x.jpg")
        img._recent_image[1]["ts"] = time.time() - (img._RECENT_IMAGE_TTL + 10)
        self.assertIsNone(img.get_recent_room_image(1))


class GeneratedImageCollectionTests(unittest.TestCase):
    def tearDown(self):
        img._generated_by_room.clear()

    def test_collect_and_take_by_room(self):
        img.start_image_collection(7)
        img.collect_generated_image(7, "AAA")
        img.collect_generated_image(7, "BBB")
        self.assertEqual(img.take_generated_images(7), ["AAA", "BBB"])
        # take clears it
        self.assertEqual(img.take_generated_images(7), [])

    def test_rooms_are_isolated(self):
        img.start_image_collection(1)
        img.start_image_collection(2)
        img.collect_generated_image(1, "A")
        self.assertEqual(img.take_generated_images(2), [])
        self.assertEqual(img.take_generated_images(1), ["A"])


class ImageCommandUsageTests(unittest.IsolatedAsyncioTestCase):
    async def test_usage_messages_without_network(self):
        text, imgs = await img.handle_image_command("!그림", [])
        self.assertIn("사용법", text)
        self.assertEqual(imgs, [])
        text, imgs = await img.handle_image_command("!이미지", [])
        self.assertIn("사용법", text)

    async def test_non_image_command_returns_none(self):
        self.assertIsNone(await img.handle_image_command("!보스매주", ["검마"]))


if __name__ == "__main__":
    unittest.main()


class EnglishImagePromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_english_prompt_is_not_translated(self):
        with mock.patch.object(img, "light_llm") as fake:
            out = await img._english_image_prompt("a cat on a sofa")
        self.assertEqual(out, "a cat on a sofa")
        fake.ainvoke.assert_not_called()

    async def test_korean_prompt_is_translated(self):
        fake = mock.Mock()
        fake.ainvoke = mock.AsyncMock(return_value=mock.Mock(content='"grilled beef intestines, food photo"'))
        with mock.patch.object(img, "light_llm", fake):
            out = await img._english_image_prompt("곱창 사진")
        self.assertEqual(out, "grilled beef intestines, food photo")

    async def test_falls_back_to_original_on_failure(self):
        fake = mock.Mock()
        fake.ainvoke = mock.AsyncMock(side_effect=RuntimeError("boom"))
        with mock.patch.object(img, "light_llm", fake):
            self.assertEqual(await img._english_image_prompt("곱창 사진"), "곱창 사진")
        fake.ainvoke = mock.AsyncMock(return_value=mock.Mock(content="구운 곱창"))
        with mock.patch.object(img, "light_llm", fake):
            self.assertEqual(await img._english_image_prompt("곱창 사진"), "곱창 사진")


class WebImageSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_html_result_is_skipped_for_the_next_image(self):
        import io as _io
        from unittest.mock import AsyncMock, MagicMock, patch as _patch

        from PIL import Image as _Image

        from app.config import settings as _settings
        from app.services import image_service as svc

        buf = _io.BytesIO()
        _Image.new("RGB", (4, 4), "red").save(buf, format="PNG")
        res = MagicMock(status_code=200)
        res.json.return_value = {"items": [{"link": "https://a/login"}, {"link": "https://b/cat.png"}]}
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=MagicMock(get=AsyncMock(return_value=res)))
        client.__aexit__ = AsyncMock(return_value=False)
        downloads = {"https://a/login": (b"<html>login</html>", "text/html"),
                     "https://b/cat.png": (buf.getvalue(), "image/png")}
        with _patch.object(_settings, "naver_client_id", "x"), _patch.object(_settings, "naver_client_secret", "y"), \
                _patch.object(svc.httpx, "AsyncClient", return_value=client), \
                _patch.object(svc, "_download_bytes", AsyncMock(side_effect=lambda u: downloads[u])):
            b64 = await svc.search_web_image_b64("고양이")
        self.assertTrue(base64.b64decode(b64).startswith(b"\xff\xd8"))  # the PNG, re-encoded as JPEG
