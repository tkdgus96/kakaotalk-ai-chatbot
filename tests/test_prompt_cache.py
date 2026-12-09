import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage

from app import graph
from app.services import usage_service as us


class CachedSystemTests(unittest.TestCase):
    def test_openai_gets_a_breakpoint_at_the_end_of_the_fixed_prompt(self):
        with patch.object(graph, "_ALL_OPENAI", True):
            msg = graph._cached_system("고정 프롬프트")
        self.assertEqual(msg.content, [{"type": "text", "text": "고정 프롬프트",
                                        "prompt_cache_breakpoint": {"mode": "explicit"}}])

    def test_other_providers_get_plain_text(self):
        with patch.object(graph, "_ALL_OPENAI", False):
            self.assertEqual(graph._cached_system("고정").content, "고정")

    def test_fixed_prompt_has_no_per_turn_values(self):
        # The cache prefix must not change between turns.
        prompt = graph.get_system_prompt("default")
        self.assertNotIn("현재 시각:", prompt)
        self.assertNotIn("현재 방 ID", prompt)


class TurnTimeTests(unittest.TestCase):
    """Every chat pass of one turn must send the same per-turn system message,
    otherwise the 2nd and 3rd pass miss the cache past the fixed prompt."""

    def _system_sent(self, state, now):
        import asyncio
        from datetime import datetime
        from unittest.mock import AsyncMock
        from app.config import settings

        model = AsyncMock(ainvoke=AsyncMock(return_value=AIMessage(content="응")))
        # No backstops: "날씨" answered in text would force a real tool call (a live
        # API request: it passed locally with a real key and failed in CI).
        with patch.object(settings, "enable_model_routing", False), \
                patch.object(graph, "_BACKSTOPS", ()), \
                patch.object(graph, "llm_with_tools", model), \
                patch.object(graph, "now_kst", return_value=datetime(2026, 12, 9, *now)), \
                patch("app.services.image_service.get_recent_room_image", return_value=None):
            asyncio.run(graph.chat(state))
        return model.ainvoke.await_args.args[0][1].content

    def test_passes_reuse_the_turn_time(self):
        from langchain_core.messages import HumanMessage, ToolMessage

        state = {"messages": [HumanMessage(content="날씨")], "room_id": 1, "sender": "a",
                 "turn_time": "2026-12-09 13:00:00 Wednesday KST"}
        first = self._system_sent(state, (13, 0, 0))
        call = AIMessage(content="", tool_calls=[{"name": "get_weather", "args": {}, "id": "c1"}])
        state["messages"] += [call, ToolMessage(content="맑음", tool_call_id="c1")]
        second = self._system_sent(state, (13, 0, 7))
        self.assertEqual(first, second)
        self.assertIn("2026-12-09 13:00:00", second)

    def test_without_turn_time_falls_back_to_now(self):
        from langchain_core.messages import HumanMessage

        state = {"messages": [HumanMessage(content="날씨")], "room_id": 1, "sender": "a"}
        self.assertIn("2026-12-09 13:05:00", self._system_sent(state, (13, 5, 0)))


class CacheWriteCostTests(unittest.TestCase):
    def test_writes_cost_more_and_reads_less_on_gpt6(self):
        plain = us._token_cost("gpt-6.1-terra", 10_000, 0)
        written = us._token_cost("gpt-6.1-terra", 10_000, 0, cache_write_tokens=10_000)
        read = us._token_cost("gpt-6.1-terra", 10_000, 0, cached_tokens=10_000)
        self.assertAlmostEqual(plain, 0.01)
        self.assertAlmostEqual(written, 0.0125)
        self.assertAlmostEqual(read, 0.0005)

    def test_older_models_have_no_write_premium(self):
        self.assertAlmostEqual(us._token_cost("gpt-4o-mini", 10_000, 0, cache_write_tokens=10_000),
                               us._token_cost("gpt-4o-mini", 10_000, 0))

    def test_record_message_usage_reads_cache_writes_from_raw_usage(self):
        resp = AIMessage(content="hi", usage_metadata={
            "input_tokens": 11720, "output_tokens": 7, "total_tokens": 11727,
            "input_token_details": {"cache_read": 11695}})
        resp.response_metadata = {"token_usage": {"prompt_tokens_details": {"cached_tokens": 11695,
                                                                            "cache_write_tokens": 25}}}
        with patch.object(us, "record_usage") as rec:
            us.record_message_usage(resp, "chat", "gpt-6.1-terra")
        self.assertEqual(rec.call_args.kwargs["cached_tokens"], 11695)
        self.assertEqual(rec.call_args.kwargs["cache_write_tokens"], 25)


if __name__ == "__main__":
    unittest.main()


class CompatProviderTests(unittest.TestCase):
    def test_compat_spec_uses_the_configured_base_url(self):
        from app import llm_factory
        from app.config import settings

        with patch.object(settings, "openai_compat_base_url", "http://localhost:1234/v1"), \
                patch.object(settings, "openai_compat_api_key", ""):
            m = llm_factory.make_chat_model("compat:qwen/qwen3.6-35b-a3b")
        self.assertEqual(m.model_name, "qwen/qwen3.6-35b-a3b")
        self.assertEqual(str(m.openai_api_base), "http://localhost:1234/v1")

    def test_compat_without_base_url_fails_clearly(self):
        from app import llm_factory
        from app.config import settings

        with patch.object(settings, "openai_compat_base_url", ""):
            with self.assertRaises(RuntimeError):
                llm_factory.make_chat_model("compat:x")


class BreakpointModelTests(unittest.TestCase):
    def test_only_gpt56_and_later_openai_models(self):
        from app.llm_factory import supports_cache_breakpoint as ok
        self.assertTrue(ok("gpt-6.1-terra"))
        self.assertTrue(ok("gpt-6-luna"))
        self.assertTrue(ok("gpt-5.6-luna"))
        self.assertFalse(ok("gpt-4o"))
        self.assertFalse(ok("gpt-4o-mini"))
        self.assertFalse(ok("gpt-5.4-mini"))
        self.assertFalse(ok("compat:qwen/qwen3.6-35b-a3b"))
        self.assertFalse(ok("anthropic:claude-haiku-5-5"))
