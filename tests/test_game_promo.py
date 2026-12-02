import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.boss.db import init_schema
from app.config import settings
from app.game_info import GAME_URL
from app.prompts import get_system_prompt
from app.services import game_promo as gp


class _Always(random.Random):
    def random(self):
        return 0.0


class _Never(random.Random):
    def random(self):
        return 0.99


class GamePromoTests(unittest.TestCase):
    def setUp(self):
        self._old = settings.boss_db_url
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'b.db'}"
        init_schema()
        gp._last_suggest.clear()

    def tearDown(self):
        settings.boss_db_url = self._old
        self._tmp.cleanup()

    def test_boredom_detection(self):
        for text in ("아 심심하다", "할 게 없네", "할거업다", "지루해 죽겠다", "겜 추천 좀", "할만한 게임 없나", "놀거리 없냐"):
            self.assertTrue(gp.is_bored(text), text)
        for text in ("내일 뭐하지", "점심 먹자", "", "어제 영화 봤는데 진짜 심심한 전개라서 끝까지 보느라 힘들었고 결말도 별로였어 다들 보지 마"):
            self.assertFalse(gp.is_bored(text), text)

    def test_chance_and_cooldown(self):
        self.assertIsNone(gp.maybe_suggest(1, "심심해", _Never()))
        msg = gp.maybe_suggest(1, "심심해", _Always())
        self.assertIn(GAME_URL, msg)
        self.assertIsNone(gp.maybe_suggest(1, "심심해", _Always()))  # 12h cooldown
        self.assertIsNotNone(gp.maybe_suggest(2, "심심해", _Always()))  # other room
        with patch.object(gp.time, "monotonic", return_value=gp.time.monotonic() + gp.COOLDOWN + 1):
            self.assertIsNotNone(gp.maybe_suggest(1, "심심해", _Always()))

    def test_room_switch_and_info(self):
        self.assertIn("껐", gp.handle_game_command(3, "!게임추천", ["끄기"]))
        self.assertIsNone(gp.maybe_suggest(3, "심심해", _Always()))
        self.assertIn("꺼짐", gp.handle_game_command(3, "!게임추천", []))
        gp.handle_game_command(3, "!게임추천", ["켜기"])
        self.assertIsNotNone(gp.maybe_suggest(3, "심심해", _Always()))
        self.assertIn(GAME_URL, gp.handle_game_command(3, "!블록스택", []))
        self.assertIsNone(gp.handle_game_command(3, "!기록", []))

    def test_system_prompt_knows_the_game(self):
        for variant in ("default", "formal", "playful"):
            self.assertIn(GAME_URL, get_system_prompt(variant))


class KakaoPlainTextTests(unittest.TestCase):
    def test_markdown_becomes_plain(self):
        from app.services.chat_service import kakao_plain_text

        self.assertEqual(kakao_plain_text("4. **Block Stack**: 해봐 [Block Stack](https://block-stack-kr.pages.dev)"),
                         "4. Block Stack: 해봐 Block Stack https://block-stack-kr.pages.dev")
        self.assertEqual(kakao_plain_text("[https://a.com](https://a.com)"), "https://a.com")
        self.assertEqual(kakao_plain_text("## 제목\n본문 2*3=6"), "제목\n본문 2*3=6")
        self.assertEqual(kakao_plain_text(""), "")
