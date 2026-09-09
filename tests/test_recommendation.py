"""Recommendation-request handling: intent detection, constraint hard-block
splitting, and recent-recommendation dedup storage/retrieval.

Offline only — SQLite in a temp dir, no network/Chroma/LLM calls.
"""

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from app.boss.db import get_conn, init_schema
from app.config import settings
from app.graph import _is_recommendation_request, _split_constraint_facts
from app.recommendation import (
    get_recent_recommendations,
    parse_recommended_items,
    record_recommendations,
    recommendation_user_key,
)


class RecommendationIntentTests(unittest.TestCase):
    def test_detects_real_log_phrasings(self):
        for msg in (
            "!ㅁㅁㅈ",
            "!뭐 먹지?",
            "!점메추",
            "!저메추",
            "!속편한 ㅁㅁㅈ",
            "!야식 추천해줘",
            "!점심 메뉴 추천",
        ):
            with self.subTest(msg=msg):
                self.assertTrue(_is_recommendation_request(msg))

    def test_ignores_unrelated_commands(self):
        for msg in ("!하이닉스 주가", "!오늘 날씨", "!기억", "!도움말"):
            with self.subTest(msg=msg):
                self.assertFalse(_is_recommendation_request(msg))

    def test_strips_sender_prefix_before_matching(self):
        self.assertTrue(_is_recommendation_request("[박민수]: !점메추"))

    def test_overdetection_on_unrelated_recommend_is_allowed_by_design(self):
        # Explicitly not a bug: harmless over-firing, per task spec.
        self.assertTrue(_is_recommendation_request("!주식 추천해줘"))


class ConstraintSplitTests(unittest.TestCase):
    def test_separates_hard_constraints_from_soft_facts(self):
        facts = [
            "[선호] 초밥을 좋아함",
            "[비선호] 샐러드를 싫어함",
            "[제약] 채식주의자다",
            "[신상] 서울에 산다",
            "[일정] 매주 화요일 저녁 약속",
        ]

        soft, hard = _split_constraint_facts(facts)

        self.assertEqual(
            soft, ["[선호] 초밥을 좋아함", "[신상] 서울에 산다", "[일정] 매주 화요일 저녁 약속"]
        )
        self.assertEqual(hard, ["[비선호] 샐러드를 싫어함", "[제약] 채식주의자다"])

    def test_empty_input(self):
        self.assertEqual(_split_constraint_facts([]), ([], []))

    def test_malformed_line_without_bracket_falls_back_to_soft(self):
        soft, hard = _split_constraint_facts(["그냥 텍스트"])

        self.assertEqual(soft, ["그냥 텍스트"])
        self.assertEqual(hard, [])


class ParseRecommendedItemsTests(unittest.TestCase):
    def test_parses_numbered_list_reply(self):
        reply = (
            "1. 샤브샤브 - 건강하고 든든해\n"
            "2. 초밥 - 가볍게 먹기 좋아\n"
            "3. 닭가슴살 샐러드: 다이어트에 좋아"
        )

        items = parse_recommended_items(reply)

        self.assertEqual(items, ["샤브샤브", "초밥", "닭가슴살 샐러드"])

    def test_parses_parenthesis_style_numbering(self):
        reply = "1) 갈비탕\n2) 순두부찌개"

        self.assertEqual(parse_recommended_items(reply), ["갈비탕", "순두부찌개"])

    def test_non_list_reply_yields_nothing(self):
        self.assertEqual(parse_recommended_items("오늘은 그냥 아무거나 먹어도 될 것 같아!"), [])

    def test_empty_input(self):
        self.assertEqual(parse_recommended_items(""), [])
        self.assertEqual(parse_recommended_items(None), [])


class _TempDbTestCase(unittest.TestCase):
    def setUp(self):
        self._old_db_url = settings.boss_db_url
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'recommendation.db'}"
        init_schema()

    def tearDown(self):
        settings.boss_db_url = self._old_db_url
        self._tmp.cleanup()


class RecommendationHistoryStorageTests(_TempDbTestCase):
    def test_records_and_recalls_recent_items(self):
        now = datetime.now().isoformat()
        record_recommendations(1, "u1", ["샤브샤브", "초밥"], now)

        recent = get_recent_recommendations(1, "u1")

        self.assertEqual(set(recent), {"샤브샤브", "초밥"})

    def test_scoped_per_room_and_user(self):
        now = datetime.now().isoformat()
        record_recommendations(1, "u1", ["샤브샤브"], now)
        record_recommendations(1, "u2", ["초밥"], now)
        record_recommendations(2, "u1", ["국밥"], now)

        self.assertEqual(get_recent_recommendations(1, "u1"), ["샤브샤브"])
        self.assertEqual(get_recent_recommendations(1, "u2"), ["초밥"])
        self.assertEqual(get_recent_recommendations(2, "u1"), ["국밥"])

    def test_excludes_rows_older_than_the_window(self):
        stale = (datetime.now() - timedelta(days=8)).isoformat()
        fresh = datetime.now().isoformat()
        record_recommendations(1, "u1", ["오래된메뉴"], stale)
        record_recommendations(1, "u1", ["최근메뉴"], fresh)

        recent = get_recent_recommendations(1, "u1", window_days=7)

        self.assertEqual(recent, ["최근메뉴"])

    def test_deduplicates_and_respects_limit(self):
        now = datetime.now().isoformat()
        record_recommendations(1, "u1", ["샤브샤브"], now)
        record_recommendations(1, "u1", ["샤브샤브"], now)

        self.assertEqual(get_recent_recommendations(1, "u1"), ["샤브샤브"])
        self.assertEqual(get_recent_recommendations(1, "u1", limit=1), ["샤브샤브"])

    def test_no_rows_for_unknown_user(self):
        self.assertEqual(get_recent_recommendations(1, "nobody"), [])

    def test_empty_items_or_user_key_is_a_noop(self):
        now = datetime.now().isoformat()
        record_recommendations(1, "u1", [], now)
        record_recommendations(1, "", ["샤브샤브"], now)

        with get_conn() as conn:
            count = conn.execute("SELECT COUNT(*) c FROM recent_recommendation").fetchone()["c"]
        self.assertEqual(count, 0)


class UserKeyFallbackTests(unittest.TestCase):
    def test_uses_user_id_when_present(self):
        self.assertEqual(recommendation_user_key("아무닉네임", 1234567890), "1234567890")

    def test_falls_back_to_sender_without_user_id(self):
        # Legacy bridge / langgraph dev playground never carry a user_id.
        self.assertEqual(recommendation_user_key("박민수", None), "박민수")


if __name__ == "__main__":
    unittest.main()
