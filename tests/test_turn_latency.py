"""Work the user does not need to wait for runs after the reply."""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage, HumanMessage

from app import graph
from app.config import settings
from app.services import chat_service


class StoreInBackgroundTests(unittest.IsolatedAsyncioTestCase):
    async def test_store_returns_before_fact_extraction_finishes(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_store(state):
            started.set()
            await release.wait()

        with patch.object(graph, "_store_facts_now", slow_store):
            out = await asyncio.wait_for(graph.store({"messages": [HumanMessage(content="안녕")]}), 1)
            self.assertEqual(out, {})
            await asyncio.wait_for(started.wait(), 1)  # still running in the background
            release.set()
            await asyncio.sleep(0)

    async def test_background_failure_is_swallowed(self):
        with patch.object(graph, "_store_facts_now", AsyncMock(side_effect=RuntimeError("down"))):
            await graph._store_facts({"messages": []})  # must not raise


class HistorySummaryCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        chat_service._HISTORY_SUMMARY.clear()

    def history(self, n):
        out = []
        for i in range(n):
            out += [HumanMessage(content=f"질문 {i}"), AIMessage(content=f"답 {i}")]
        return out

    async def test_same_window_is_summarized_once(self):
        llm = AsyncMock(ainvoke=AsyncMock(return_value=AIMessage(content="요약")))
        msgs = self.history(settings.max_history_messages)
        with patch.object(chat_service, "light_llm", llm):
            self.assertEqual(await chat_service.summarize_history(msgs, 7), "요약")
            self.assertEqual(await chat_service.summarize_history(msgs, 7), "요약")
            self.assertEqual(llm.ainvoke.await_count, 1)
            await chat_service.summarize_history(msgs + self.history(1), 7)  # window moved
            self.assertEqual(llm.ainvoke.await_count, 2)

    async def test_prefetch_fills_the_cache_for_the_next_turn(self):
        llm = AsyncMock(ainvoke=AsyncMock(return_value=AIMessage(content="미리 만든 요약")))
        msgs = self.history(settings.max_history_messages)

        class History:
            messages = msgs

        with patch.object(chat_service, "light_llm", llm):
            await chat_service.prepare_next_summary(7, History())
            self.assertEqual(await chat_service.summarize_history(msgs, 7), "미리 만든 요약")
        self.assertEqual(llm.ainvoke.await_count, 1)


if __name__ == "__main__":
    unittest.main()
