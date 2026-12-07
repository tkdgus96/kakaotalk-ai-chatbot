import json
import tempfile
import unittest
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage

from app.boss.db import get_conn, init_schema
from app.config import settings
from app import graph
from app.llm_factory import count_tokens
from app.services import ops_service, report_service


class ContextSizeTests(unittest.TestCase):
    def setUp(self):
        self._old = settings.boss_db_url
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'b.db'}"
        init_schema()

    def tearDown(self):
        settings.boss_db_url = self._old
        self._tmp.cleanup()

    def test_count_tokens(self):
        self.assertEqual(count_tokens(""), 0)
        self.assertGreater(count_tokens("오늘 저녁 뭐 먹지"), 3)

    def test_records_block_sizes_and_reports_them(self):
        history = [HumanMessage(content="어제 뭐 먹었어?"), AIMessage(content="김치찌개 먹었다고 했잖아")]
        for buf in ("짧은 채팅", "아주 긴 최근 채팅 " * 200):
            graph._record_context_sizes(1, "a", {"buffer": buf, "context": "", "quoted": "원문"}, history)
        with get_conn() as conn:
            sizes = json.loads(conn.execute("SELECT detail FROM ops_event WHERE kind='context'").fetchone()["detail"])
        self.assertEqual(sizes["history_msgs"], 2)
        self.assertGreater(sizes["history"], 0)
        self.assertEqual(sizes["context"], 0)

        stats = ops_service.context_stats(1)
        self.assertEqual(stats["turns"], 2)
        self.assertNotIn("context", stats["blocks"])  # never non-zero
        p50, p90, mx = stats["blocks"]["buffer"]
        self.assertLessEqual(p50, mx)
        self.assertEqual(p90, mx)

        text = report_service.build_report(days=1, detailed=True)
        self.assertIn("[맥락 크기] 질문 2건", text)
        self.assertIn("최근 채팅", text)


if __name__ == "__main__":
    unittest.main()
