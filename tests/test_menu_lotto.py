import random
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app.boss.db import init_schema
from app.config import settings
from app.services import lotto, menu_pick


class LottoTests(unittest.TestCase):
    def test_numbers_are_six_distinct_within_45(self):
        for s in lotto.pick_sets(5, random.Random(0)):
            self.assertEqual(len(set(s)), 6)
            self.assertTrue(all(1 <= x <= 45 for x in s))
        self.assertEqual(len(lotto.pick_sets(99)), lotto.MAX_SETS)

    def test_odds(self):
        ways = {r: w for r, w, _ in lotto.rank_ways()}
        self.assertEqual(lotto.TOTAL, 8_145_060)
        self.assertEqual(ways, {1: 1, 2: 6, 3: 228, 4: 11_115, 5: 182_780})
        self.assertIn("8,145,060분의 1", lotto.odds_text())

    def test_command(self):
        self.assertIn("5등", lotto.handle_lotto_command(["확률"]))
        out = lotto.handle_lotto_command(["3게임"], random.Random(1))
        self.assertIn("C:", out)
        self.assertNotIn("D:", out)


class MenuTests(unittest.TestCase):
    def setUp(self):
        self._old = settings.boss_db_url
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'm.db'}"
        init_schema()

    def tearDown(self):
        settings.boss_db_url = self._old
        self._tmp.cleanup()

    def test_split_options(self):
        self.assertEqual(menu_pick.split_options("자담치킨,푸라닭치킨,처갓집양념치킨 중에 무엇을 먹을까?"),
                         ["자담치킨", "푸라닭치킨", "처갓집양념치킨"])
        self.assertEqual(menu_pick.split_options("돼지고기vs소고기 뭐를 먹을까?"), ["돼지고기", "소고기"])
        self.assertEqual(menu_pick.split_options("짜장 or 짬뽕"), ["짜장", "짬뽕"])

    def test_shortlist_filters_and_skips_recent(self):
        now = datetime(2026, 12, 3, 18)
        for seed in range(20):
            cands, note = menu_pick.shortlist("매운거", "저녁", ["김치찌개"], now, random.Random(seed))
            self.assertTrue(cands)
            self.assertNotIn("김치찌개", cands)
            for name in cands:
                self.assertIn("매운", menu_pick._MENUS[name])
        self.assertEqual(menu_pick.meal_for(datetime(2026, 12, 3, 23)), "야식")
        self.assertTrue(menu_pick.shortlist("외계인 요리", "저녁", now=now)[1] == "")

    def test_find_menus_takes_the_first_named_menu(self):
        reply = "비 오는 날엔 부대찌개 어때? 별로면 짬뽕이나 쌀국수도 좋아"
        self.assertEqual(menu_pick.find_menus(reply), ["부대찌개", "짬뽕", "쌀국수"])
        self.assertEqual(menu_pick.find_menus("닭가슴살 샐러드 추천"), ["닭가슴살 샐러드"])

    def test_pick_one(self):
        out = menu_pick.handle_pick_command(["짜장,", "짬뽕"], rng=random.Random(0))
        self.assertTrue(out.startswith(("짜장!", "짬뽕!")))
        self.assertIn("두 개 이상", menu_pick.handle_pick_command(["짜장"]))

    def test_image_usage_records_the_requester(self):
        from app.boss.db import get_conn
        from app.services import usage_service

        usage_service.set_requester(5, "짜핏")
        usage_service.record_image_usage("gpt-image-2", quality="medium")
        with get_conn() as c:
            row = c.execute("SELECT room_id, sender FROM llm_usage WHERE kind='image_gen'").fetchone()
        self.assertEqual((row["room_id"], row["sender"]), (5, "짜핏"))
        usage_service.set_requester(None, None)


if __name__ == "__main__":
    unittest.main()
