import asyncio
import base64
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.boss.db import init_schema
from app.config import settings
from app.services import image_service, meso_chart
from app.tools import meso

_HTML = """
<div class="sort-btn sort-rate-column" id="sort-rate">15시기준</div>
<div class="ranking-list" id="rankingList">
  <div class="ranking-item "
       data-sid="2119" data-slug="scania" data-name="스카니아"
       data-price="1507" data-raw-price="1507" data-rate="0.03" data-order="4">
  </div>
  <div class="ranking-gamebit-promo">게임비트</div>
  <div class="ranking-item "
       data-sid="2120" data-slug="luna" data-name="루나"
       data-price="1553" data-raw-price="1553" data-rate="4.52" data-order="5">
  </div>
  <div class="ranking-item " data-sid="2124" data-slug="elysium" data-name="엘리시움"
       data-price="1501" data-rate="-3.91">
  </div>
  <div class="ranking-item " data-sid="2116" data-slug="red" data-name="레드"
       data-price="1541" data-rate="0">
  </div>
</div>
"""
NOW = meso_chart._kst().replace(minute=0, second=0, microsecond=0)


class _DbCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = settings.boss_db_url
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'meso.db'}"
        init_schema()

    def tearDown(self):
        settings.boss_db_url = self._old
        self._tmp.cleanup()

    def fill(self, server, hours, start=1500):
        for i in range(hours * 6):
            at = NOW - timedelta(minutes=10 * (hours * 6 - i))
            meso_chart.record([{"name_ko": server, "price_won_per_eok": start + (i % 7) - 3}], at)


class ParseTest(unittest.TestCase):
    def test_reads_every_ranking_item(self):
        snap = meso.parse_gamebit(_HTML)
        names = [s["name_ko"] for s in snap["servers"]]
        self.assertEqual(names, ["스카니아", "루나", "엘리시움", "레드"])
        self.assertEqual(snap["servers"][0]["price_won_per_eok"], 1507)
        self.assertEqual(snap["servers"][2]["change_percent"], -3.91)
        self.assertEqual(snap["snapshot_label"], "15시기준")

    def test_layout_change_raises(self):
        with self.assertRaises(RuntimeError):
            meso.parse_gamebit("<html>nothing</html>")

    def test_server_names(self):
        self.assertEqual(meso._normalize_server(""), meso.MAIN)
        self.assertEqual(meso._normalize_server("전체"), None)
        self.assertEqual(meso._normalize_server("스칸"), "스카니아")


class CandleTest(_DbCase):
    def test_hourly_candles_take_open_high_low_close(self):
        t = datetime(2026, 12, 8, 10, 0)
        samples = [(t, 100), (t + timedelta(minutes=10), 120), (t + timedelta(minutes=20), 90),
                   (t + timedelta(minutes=50), 110), (t + timedelta(hours=1), 105)]
        c = meso_chart.candles(samples, daily=False)
        self.assertEqual(len(c), 2)
        self.assertEqual((c[0].open, c[0].high, c[0].low, c[0].close), (100, 120, 90, 110))
        self.assertEqual(c[1].open, 105)

    def test_period_follows_history_length(self):
        self.fill("엘리시움", 30)
        self.fill("스카니아", 24 * 5)
        short, daily = meso_chart.server_candles("엘리시움", NOW)
        self.assertFalse(daily)
        self.assertEqual(len(short), 30)
        long, daily = meso_chart.server_candles("스카니아", NOW)
        self.assertTrue(daily)
        self.assertEqual(len(long), 6)  # 5 full days plus the start of today

    def test_old_rows_are_purged(self):
        meso_chart.record([{"name_ko": "루나", "price_won_per_eok": 1}], NOW - timedelta(days=200))
        meso_chart.record([{"name_ko": "루나", "price_won_per_eok": 2}], NOW)
        self.assertEqual([p for _, p in meso_chart.history("루나", NOW - timedelta(days=365))], [2])

    def test_render(self):
        self.assertIsNone(meso_chart.render(["루나"], {}, now=NOW))
        self.fill("루나", 2)
        self.assertIsNone(meso_chart.render(["루나"], {}, now=NOW))  # 2 candles: still collecting
        self.fill("루나", 10)
        png = base64.b64decode(meso_chart.render(list(meso_chart.MAIN_SERVERS), {}, now=NOW))
        self.assertTrue(png.startswith(b"\x89PNG"))


class ToolTest(_DbCase):
    def setUp(self):
        super().setUp()
        meso._CACHE.update(snap=None, at=None)
        image_service.take_generated_images(7)

    def run_tool(self, server):
        cfg = {"configurable": {"room_id": 7}}
        with patch.object(meso, "_fetch_gamebit", AsyncMock(return_value=meso.parse_gamebit(_HTML))):
            out = asyncio.run(meso.get_maple_meso_price.ainvoke({"server": server}, config=cfg))
        return json.loads(out), image_service.take_generated_images(7)

    def test_no_chart_until_history(self):
        data, images = self.run_tool("")
        self.assertEqual([s["name_ko"] for s in data["servers"]], ["스카니아", "루나", "엘리시움"])
        self.assertFalse(data["chart_sent"])
        self.assertEqual(images, [])

    def test_default_is_main_servers_with_chart(self):
        self.fill("스카니아", 5)
        data, images = self.run_tool("")
        self.assertTrue(data["chart_sent"])
        self.assertEqual(len(images), 1)

    def test_named_server(self):
        self.fill("레드", 5)
        data, images = self.run_tool("레드")
        self.assertEqual(data["server"]["name_ko"], "레드")
        self.assertTrue(data["chart_sent"])
        self.assertEqual(len(images), 1)

    def test_unknown_server_sends_no_chart(self):
        data, images = self.run_tool("없는서버")
        self.assertIsNone(data["server"])
        self.assertFalse(data["chart_sent"])
        self.assertEqual(images, [])


if __name__ == "__main__":
    unittest.main()
