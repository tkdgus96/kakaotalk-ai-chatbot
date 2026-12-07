import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage, HumanMessage

from app import graph
from app.boss.db import get_conn, init_schema
from app.config import settings
from app.services import report_service


class BackstopTests(unittest.TestCase):
    def setUp(self):
        self._old = settings.boss_db_url
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'b.db'}"
        init_schema()

    def tearDown(self):
        settings.boss_db_url = self._old
        self._tmp.cleanup()

    def run_chat(self, query, first_reply):
        tool_call = AIMessage(content="", tool_calls=[{"name": "recommend_menu", "args": {}, "id": "c1"}])
        state = {"messages": [HumanMessage(content=query)], "room_id": 1, "sender": "a"}
        with patch.object(settings, "enable_model_routing", False), \
                patch.object(graph, "llm_with_tools", AsyncMock(ainvoke=AsyncMock(return_value=AIMessage(content=first_reply)))), \
                patch.object(graph, "llm_with_tools_required", AsyncMock(ainvoke=AsyncMock(return_value=tool_call))) as req, \
                patch.object(graph, "llm_force_image", AsyncMock(ainvoke=AsyncMock(return_value=tool_call))) as img, \
                patch("app.services.image_service.get_recent_room_image", return_value=None):
            out = asyncio.run(graph.chat(state))
        return out, req.ainvoke, img.ainvoke

    def fired(self):
        with get_conn() as conn:
            return [r["name"] for r in conn.execute("SELECT name FROM ops_event WHERE kind='backstop'")]

    def test_menu_ask_without_tool_is_forced_and_recorded(self):
        out, req, img = self.run_chat("!저메추", "국물 요리 어때?")
        self.assertTrue(out["_forced_tool"])
        req.assert_awaited_once()
        self.assertIn("recommend_menu", req.await_args.args[0][-1].content)  # the nudge
        img.assert_not_awaited()
        self.assertEqual(self.fired(), ["menu"])
        self.assertIn("[도구 강제 재시도] 메뉴 1회", report_service.build_report(days=1))

    def test_image_refusal_uses_the_image_model_without_a_nudge(self):
        out, req, img = self.run_chat("고양이 그려줘", "미안, 나는 이미지를 생성할 수 없어.")
        img.assert_awaited_once()
        req.assert_not_awaited()
        self.assertEqual(self.fired(), ["image"])

    def test_plain_answer_fires_nothing(self):
        out, req, img = self.run_chat("안녕", "안녕! 반가워")
        self.assertNotIn("_forced_tool", out)
        req.assert_not_awaited()
        self.assertEqual(self.fired(), [])

    def test_rule_order_is_fixed(self):
        self.assertEqual([b.name for b in graph._BACKSTOPS], ["image", "notify", "fresh", "menu"])


if __name__ == "__main__":
    unittest.main()
