import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from app.boss.db import init_schema
from app.boss.utils.week import KST
from app.chat_log import add_chat_log, init_chat_log_schema
from app.config import settings
from app.services import room_stats as rs
from app.user_identity import record_alias

NOW = datetime(2026, 12, 2, 18, 0, tzinfo=KST)  # Wednesday


class RoomStatsTests(unittest.TestCase):
    def setUp(self):
        self._old = settings.boss_db_url
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 's.db'}"
        init_schema()
        init_chat_log_schema()
        self._now = patch.object(rs, "now_kst", return_value=NOW)
        self._now.start()
        # user 1 renamed on 12/1; Iris (bot) and 온반봇 must not count
        record_alias(9, 1, "철수(70.1)", "2026-11-24T00:00:00"); record_alias(9, 1, "철수(70.1)", "2026-11-30T23:59:00")
        record_alias(9, 1, "철수(69.8)", "2026-12-01T00:00:00"); record_alias(9, 1, "철수(69.8)", "2026-12-02T23:00:00")
        rows = [
            ("2026-11-25T23:10:00", "철수(70.1)", "검마 가자 https://a.com"),   # last week (Wed)
            ("2026-11-26T23:20:00", "영희", "검마 몇시"),
            ("2026-11-27T22:00:00", "철수(70.1)", "(사진)"),
            ("2026-12-01T23:05:00", "철수(69.8)", "검마 오늘 갑니다"),         # this week
            ("2026-12-02T23:00:00", "철수(69.8)", "점심 뭐먹지"),
            ("2026-12-02T10:00:00", "영희", "점심 국밥"),
            ("2026-12-02T10:01:00", "Iris", "봇 답변"),
            ("2026-12-02T10:02:00", "온반봇", "봇 답변2"),
            ("2026-11-18T12:00:00", "영희", "그 전주 메시지"),             # week before last
            ("2026-12-02T11:00:00", "영희", "사진"),                         # legacy photo marker
            ("2026-12-02T11:01:00", "영희", "샵검색: 국밥 맛집"),
            ("2026-12-02T11:02:00", "영희", "철수 검마 가자"),               # nickname word is skipped
        ]
        for at, who, text in rows:
            add_chat_log(9, who, text, at)

    def tearDown(self):
        self._now.stop()
        settings.boss_db_url = self._old
        self._tmp.cleanup()

    def test_window(self):
        self.assertEqual(rs.window("")[0], "오늘")
        self.assertEqual(rs.window("", default="최근 7일")[0], "최근 7일")
        label, start, end = rs.window("지난주")
        self.assertEqual((label, start.day, end.day), ("지난주", 23, 30))
        self.assertEqual(rs.window("이번 주")[1].day, 30)
        self.assertEqual(rs.window("30일")[0], "최근 30일")

    def test_room_text(self):
        text = rs.room_text(9, "최근 14일")
        self.assertIn("메시지 9개 · 2명", text)          # bots excluded, renames merged
        self.assertIn("철수(69.8) 44%", text)
        self.assertIn("오후 11시(4)", text)
        words = text.split("많이 나온 말:")[1].split("\n")[0]
        self.assertTrue(words.strip().startswith("검마"))
        for junk in ("사진", "샵검색", "철수"):
            self.assertNotIn(junk, words)
        self.assertIn("사진 2장 · 링크 1개", text)

    def test_me_text(self):
        text = rs.me_text(9, 1, "철수(69.8)", "최근 14일")
        self.assertIn("[철수(69.8)님 대화 통계] 최근 14일", text)
        self.assertIn("메시지 4개 · 방 전체의 44.4% · 2명 중 2위", text)
        self.assertIn("주로 말하는 시간: 오후 11시", text)
        self.assertIn("기록된 메시지가 없어요", rs.me_text(9, 42, "새사람", "최근 14일"))

    def test_weekly_report(self):
        text = rs.weekly_report(9, NOW)
        self.assertTrue(text.startswith("[지난주 방 리포트] 11/23~11/29 · 메시지 3개 · 2명"))
        self.assertIn("그 전주보다 메시지 200% 많아요 (1개 → 3개)", text)
        self.assertIsNone(rs.weekly_report(77, NOW))

    def test_commands_and_switch(self):
        self.assertIn("방 통계", rs.handle_stats_command(9, "a", None, "!방통계", ["최근", "14일"]))
        self.assertIn("켜짐", rs.handle_stats_command(9, "a", None, "!방리포트", ["켜기"]) + rs.handle_stats_command(9, "a", None, "!방리포트", []))
        self.assertIn("지난주 방 리포트", rs.handle_stats_command(9, "a", None, "!방리포트", ["미리보기"]))
        self.assertIsNone(rs.handle_stats_command(9, "a", None, "!기록", []))

    def test_weekly_post_once(self):
        import asyncio

        from app.boss.db import get_conn

        rs.handle_stats_command(9, "a", None, "!방리포트", ["켜기"])
        with patch("app.services.iris_service.get_bot_user_id", return_value=None):
            self.assertEqual(asyncio.run(rs.post_weekly_reports(NOW)), 1)
            self.assertEqual(asyncio.run(rs.post_weekly_reports(NOW)), 0)  # dedup
        with get_conn() as conn:
            msg = conn.execute("SELECT message FROM bot_outbox WHERE room_id=9").fetchone()["message"]
        self.assertIn("지난주 방 리포트", msg)


if __name__ == "__main__":
    unittest.main()
