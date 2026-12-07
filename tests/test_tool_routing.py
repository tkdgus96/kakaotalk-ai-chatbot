import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app import graph, tool_routing as tr
from app.config import settings
from app.tools import tools


class GroupTableTests(unittest.TestCase):
    def test_every_grouped_name_is_a_real_tool(self):
        names = {t.name for t in tools}
        for group, members in tr.GROUPS.items():
            self.assertTrue(set(members) <= names, group)
        self.assertIn("load_tools", tr.CORE)
        self.assertIn("recommend_menu", tr.CORE)
        self.assertNotIn("starforce_simulate", tr.CORE)

    def test_tools_for_keeps_core_and_adds_groups_in_order(self):
        core_only = [t.name for t in tr.tools_for(frozenset())]
        self.assertEqual(set(core_only), set(tr.CORE))
        with_maple = [t.name for t in tr.tools_for(frozenset({"maple"}))]
        self.assertIn("cube_simulate", with_maple)
        self.assertNotIn("get_stock_quote", with_maple)
        self.assertLess(len(core_only), len(tools))

    def test_keyword_hints(self):
        self.assertEqual(tr.keyword_groups("200제 17성에서 22성 스타포스"), {"maple"})
        self.assertIn("stock", tr.keyword_groups("삼성전자 주가 8만원 되면 알려줘"))
        self.assertIn("alarm", tr.keyword_groups("삼성전자 주가 8만원 되면 알려줘"))
        self.assertEqual(tr.keyword_groups("안녕 오늘 기분 어때"), set())


class ClassifyTests(unittest.TestCase):
    def run_classify(self, reply=None, error=None, query="그 캐릭터 전투력 얼마야?"):
        fake = AsyncMock()
        if error:
            fake.ainvoke = AsyncMock(side_effect=error)
        else:
            fake.ainvoke = AsyncMock(return_value=AIMessage(content=reply))
        msgs = [HumanMessage(content="온반 캐릭터 조회해줘"), AIMessage(content="온반은 285레벨이야"),
                HumanMessage(content=query)]
        with patch.object(tr, "light_llm", fake), patch.object(settings, "enable_tool_routing", True):
            out = asyncio.run(tr.classify(msgs, query))
        return out, fake.ainvoke

    def test_model_pick_plus_keyword_hint(self):
        out, call = self.run_classify('{"groups": ["maple", "nonsense"]}')
        self.assertEqual(out, {"maple"})
        sent = call.await_args.args[0][1].content
        self.assertIn("[앞 대화]", sent)
        self.assertIn("온반은 285레벨", sent)

    def test_empty_pick_still_gets_keyword_groups(self):
        out, _ = self.run_classify('{"groups": []}', query="17성 스타포스 비용")
        self.assertEqual(out, {"maple"})

    def test_failure_sends_every_tool(self):
        out, _ = self.run_classify(error=RuntimeError("down"))
        self.assertIsNone(out)
        out, _ = self.run_classify("모르겠어")
        self.assertIsNone(out)

    def test_switched_off(self):
        with patch.object(settings, "enable_tool_routing", False):
            self.assertIsNone(asyncio.run(tr.classify([HumanMessage(content="x")], "x")))


class TurnModelTests(unittest.TestCase):
    def test_no_groups_uses_the_module_models(self):
        models = graph._models_for_turn({"messages": [HumanMessage(content="x")]})
        self.assertIs(models["llm_with_tools"], graph.llm_with_tools)

    def test_load_tools_call_adds_its_group(self):
        msgs = [HumanMessage(content="큐브 얼마 들어?"),
                AIMessage(content="", tool_calls=[{"name": "load_tools", "args": {"group": "maple"}, "id": "1"}]),
                ToolMessage(content="maple 도구를 불러왔어", tool_call_id="1")]
        self.assertEqual(tr.loaded_this_turn(msgs), {"maple"})
        with patch.object(graph, "_bound_models", wraps=graph._bound_models) as bound:
            graph._models_for_turn({"messages": msgs, "tool_groups": []})
        bound.assert_called_once_with(frozenset({"maple"}))

    def test_load_tools_before_the_last_question_does_not_count(self):
        msgs = [AIMessage(content="", tool_calls=[{"name": "load_tools", "args": {"group": "maple"}, "id": "1"}]),
                HumanMessage(content="안녕")]
        self.assertEqual(tr.loaded_this_turn(msgs), set())


if __name__ == "__main__":
    unittest.main()
