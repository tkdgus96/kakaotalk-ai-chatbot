import tempfile
import unittest
from pathlib import Path

from app.boss.db import get_conn, init_schema
from app.config import settings
from app.graph import _needs_fresh_tool
from app.services import feedback_service as fb


class ToolForceTests(unittest.TestCase):
    def test_fresh_questions_force_tool(self):
        self.assertTrue(_needs_fresh_tool("!삼성전자 주가 얼마야"))
        self.assertTrue(_needs_fresh_tool("!오늘 날씨"))
        self.assertTrue(_needs_fresh_tool("!엔비디아 최근 실적"))
        self.assertTrue(_needs_fresh_tool("!비트코인 시세"))

    def test_evergreen_does_not_force(self):
        self.assertFalse(_needs_fresh_tool("!물의 끓는점은"))
        self.assertFalse(_needs_fresh_tool("!파이썬 리스트랑 튜플 차이"))
        self.assertFalse(_needs_fresh_tool("!ㅋㅋ 뭐하냐"))


class MenuAskTests(unittest.TestCase):
    def test_menu_asks_force_the_menu_tool(self):
        from app.graph import _is_menu_ask

        for q in ("!저메추", "[a]: !ㅁㅁㅈ", "!점메추 가벼운거", "!뭐 먹지", "!자메추"):
            self.assertTrue(_is_menu_ask(q), q)
        self.assertFalse(_is_menu_ask("!오늘 날씨"))
        # A drawing request that mentions a menu goes to the image tool, not recommend_menu.
        self.assertFalse(_is_menu_ask("[a]: !저녁메뉴 추천을 이미지로 그려줘"))


class CorrectionDetectTests(unittest.TestCase):
    def test_is_correction(self):
        self.assertTrue(fb.is_correction("아니 그거 틀렸어"))
        self.assertTrue(fb.is_correction("이미 나왔는데.."))
        self.assertTrue(fb.is_correction("[a]: 그게 아니라니까"))
        self.assertFalse(fb.is_correction("고마워 정확하네"))
        self.assertFalse(fb.is_correction("오늘 날씨 알려줘"))


class FeedbackLogTests(unittest.TestCase):
    def setUp(self):
        self._old = settings.boss_db_url
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'f.db'}"
        init_schema()

    def tearDown(self):
        settings.boss_db_url = self._old
        self._tmp.cleanup()

    def test_record_and_recent(self):
        fb.record_correction(1, "박민수", "이미 나왔는데", "엔비디아 실적?", "아직 발표 전이야")
        rows = fb.recent_feedback(1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sender"], "박민수")
        with get_conn() as c:
            n = c.execute("SELECT COUNT(*) c FROM feedback_log").fetchone()["c"]
        self.assertEqual(n, 1)

    def test_only_corrections_right_after_the_bot_count(self):
        from unittest import mock

        fb._LAST_ANSWER.clear()
        # No bot answer yet: room chatter with a marker word is not a correction.
        self.assertFalse(fb.maybe_log_correction(7, "a", "그게 아니라 숙취가"))
        fb.note_bot_answer(7, "[a]: !로또 번호", "3, 15, 56")
        # The bot's own messages never count.
        self.assertFalse(fb.maybe_log_correction(7, "Iris", "앗, 실수였어! 잘못된 숫자야"))
        self.assertTrue(fb.maybe_log_correction(7, "a", "!45까지인데 56은 틀렸잖아", is_command=True))
        now = fb._LAST_ANSWER[7][0]
        with mock.patch("time.monotonic", return_value=now + 300):
            # 5 minutes later plain chatter is ignored, a !message or a reply to the bot is not.
            self.assertFalse(fb.maybe_log_correction(7, "b", "거짓말 하지마 ㅋㅋ"))
            self.assertTrue(fb.maybe_log_correction(7, "b", "그거 틀렸어", quoted_sender="온반봇"))
        with mock.patch("time.monotonic", return_value=now + 3600):
            self.assertFalse(fb.maybe_log_correction(7, "b", "!그거 틀렸어", is_command=True))
        with get_conn() as c:
            rows = c.execute("SELECT prev_question FROM feedback_log").fetchall()
        self.assertEqual([r["prev_question"] for r in rows], ["[a]: !로또 번호"] * 2)


if __name__ == "__main__":
    unittest.main()
