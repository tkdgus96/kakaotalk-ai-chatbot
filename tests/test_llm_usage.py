import asyncio
import unittest
import uuid
from unittest.mock import patch

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from app.config import settings
from app.llm_factory import compat_prefix, text_of
from app.llm_usage import LLMUsageCallback
from app.services import usage_service as us


class TextOfTests(unittest.TestCase):
    def test_string_and_block_list(self):
        self.assertEqual(text_of(AIMessage(content="안녕")), "안녕")
        blocks = [{"type": "text", "text": "안녕"}, {"type": "tool_use", "id": "x"}, {"type": "text", "text": "!"}]
        self.assertEqual(text_of(AIMessage(content=blocks)), "안녕!")
        self.assertEqual(text_of([{"type": "output_text", "text": "a"}, "b"]), "ab")
        self.assertEqual(text_of(None), "")


class UsageCallbackTests(unittest.TestCase):
    def run_cb(self, cb, metadata, model_name="gpt-6.1-terra-2026-11-01", requester=(None, None)):
        msg = AIMessage(content="x", usage_metadata={"input_tokens": 100, "output_tokens": 5, "total_tokens": 105},
                        response_metadata={"model_name": model_name} if model_name else {})
        result = LLMResult(generations=[[ChatGeneration(message=msg)]])
        rid = uuid.uuid4()

        async def go():
            await cb.on_chat_model_start({}, [], run_id=rid, metadata=metadata)
            await cb.on_llm_end(result, run_id=rid)

        with patch.object(us, "record_message_usage") as rec, \
                patch.object(us, "current_requester", return_value=requester):
            asyncio.run(go())
        return rec.call_args.args

    def test_records_the_model_that_answered_and_the_call_kind(self):
        args = self.run_cb(LLMUsageCallback("gpt-6.1-terra"),
                           {"usage_role": "chat", "usage_kind": "summary", "usage_room": 5})
        _, kind, model, room, sender = args
        self.assertEqual((kind, model, room, sender), ("summary", "gpt-6.1-terra-2026-11-01", 5, None))

    def test_falls_back_to_role_and_current_requester(self):
        args = self.run_cb(LLMUsageCallback("gpt-6-luna"), {"usage_role": "light"}, model_name=None,
                           requester=(7, "온반"))
        self.assertEqual(args[1:], ("light", "gpt-6-luna", 7, "온반"))

    def test_compat_models_keep_their_prefix(self):
        args = self.run_cb(LLMUsageCallback("local:qwen", prefix="local:"), {"usage_role": "chat"},
                           model_name="qwen/qwen3.6-35b-a3b")
        self.assertEqual(args[2], "local:qwen/qwen3.6-35b-a3b")


class CompatPricingTests(unittest.TestCase):
    def test_local_is_free_and_openrouter_is_priced(self):
        self.assertEqual(us._token_cost("local:qwen/qwen3.6-35b-a3b", 10_000, 100), 0.0)
        self.assertAlmostEqual(us._token_cost("compat:openai/gpt-oss-20b", 1_000_000, 0), 0.03)

    def test_prefix_follows_the_server_address(self):
        for url, want in (("http://localhost:1234/v1", "local:"), ("http://192.168.0.20:11434/v1", "local:"),
                          ("http://mac-mini.local:1234/v1", "local:"), ("https://openrouter.ai/api/v1", "compat:")):
            with patch.object(settings, "openai_compat_base_url", url):
                self.assertEqual(compat_prefix(), want, url)


if __name__ == "__main__":
    unittest.main()
