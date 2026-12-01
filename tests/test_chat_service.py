"""Failure-path tests for handle_chat's command (LLM) route.

Offline only. The LangGraph pipeline itself is monkeypatched (graph.ainvoke),
and SQLChatMessageHistory is swapped for an in-memory fake so no Postgres/
network is needed. The boss-feature SQLite DB is redirected to a tempdir
(same pattern as tests/test_iris_service.py / tests/test_user_identity.py).
"""

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from langchain_core.messages import AIMessage

from app.boss.db import init_schema
from app.config import settings
from app.models import KakaoMsg
from app.services import chat_service


class _FakeHistory:
    """Records add_user_message/add_ai_message calls so tests can assert the
    exception path never pollutes history."""

    instances: list["_FakeHistory"] = []

    def __init__(self, session_id=None, connection_string=None):
        self.session_id = session_id
        self.messages = []
        self.user_messages: list[str] = []
        self.ai_messages: list[str] = []
        _FakeHistory.instances.append(self)

    def add_user_message(self, content):
        self.user_messages.append(content)

    def add_ai_message(self, content):
        self.ai_messages.append(content)


class _ChatServiceTestCase(unittest.IsolatedAsyncioTestCase):
    ROOM_ID = 42

    def setUp(self):
        self._old_db_url = settings.boss_db_url
        self._old_rooms = settings.allowed_rooms
        self._old_chat_limit = settings.chat_per_min_limit
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'chat_service.db'}"
        settings.allowed_rooms = {self.ROOM_ID}
        settings.chat_per_min_limit = 100  # keep the throttle out of the way by default
        init_schema()

        _FakeHistory.instances = []
        chat_service._throttle_notified_rooms.clear()
        chat_service._throttle_notified_window = None

        self._history_patch = patch.object(chat_service, "SQLChatMessageHistory", _FakeHistory)
        self._history_patch.start()

    def tearDown(self):
        self._history_patch.stop()
        settings.boss_db_url = self._old_db_url
        settings.allowed_rooms = self._old_rooms
        settings.chat_per_min_limit = self._old_chat_limit
        self._tmp.cleanup()

    def _msg(self, text="!테스트", is_command=True, sender="박민수"):
        return KakaoMsg(
            room_id=self.ROOM_ID, room="테스트방", msg=text, sender=sender, is_command=is_command
        )


class PipelineExceptionTests(_ChatServiceTestCase):
    async def test_graph_exception_returns_fallback_and_leaves_history_untouched(self):
        with patch.object(chat_service.graph, "ainvoke", side_effect=RuntimeError("boom")):
            with self.assertLogs(chat_service.logger, level="ERROR") as log_ctx:
                result = await chat_service.handle_chat(self._msg())

        self.assertEqual(result, {"answer": chat_service.PIPELINE_ERROR_FALLBACK})
        # logger.exception must fire (traceback preserved for diagnosis).
        self.assertTrue(any("chat pipeline failed" in m for m in log_ctx.output))

        # No half-finished exchange left behind in history.
        self.assertEqual(len(_FakeHistory.instances), 1)
        history = _FakeHistory.instances[0]
        self.assertEqual(history.user_messages, [])
        self.assertEqual(history.ai_messages, [])

    async def test_history_read_exception_also_falls_back(self):
        """Guard covers the whole command path, not just graph.ainvoke —
        history.messages (DB read) throwing must degrade the same way."""

        class _BrokenHistory(_FakeHistory):
            @property
            def messages(self):
                raise RuntimeError("db unavailable")

            @messages.setter
            def messages(self, value):
                pass

        with patch.object(chat_service, "SQLChatMessageHistory", _BrokenHistory):
            with self.assertLogs(chat_service.logger, level="ERROR"):
                result = await chat_service.handle_chat(self._msg())

        self.assertEqual(result, {"answer": chat_service.PIPELINE_ERROR_FALLBACK})


class EmptyAnswerTests(_ChatServiceTestCase):
    async def _run_with_answer(self, content):
        fake_result = {"messages": [AIMessage(content=content)]} if content is not None else {
            "messages": []
        }
        with patch.object(chat_service.graph, "ainvoke", return_value=fake_result):
            return await chat_service.handle_chat(self._msg())

    async def test_command_with_empty_answer_gets_fallback(self):
        result = await self._run_with_answer("")

        self.assertEqual(result, {"answer": chat_service.EMPTY_ANSWER_FALLBACK})

    async def test_command_with_no_ai_message_gets_fallback(self):
        result = await self._run_with_answer(None)

        self.assertEqual(result, {"answer": chat_service.EMPTY_ANSWER_FALLBACK})

    async def test_command_with_real_answer_is_returned_unchanged(self):
        result = await self._run_with_answer("정상 답변이야")

        self.assertEqual(result, {"answer": "정상 답변이야"})

    async def test_non_command_message_stays_silent_even_when_empty(self):
        # Non-command (buffered chit-chat) path must never be touched by the
        # empty-answer fallback — the bot should not interject in idle chat.
        msg = self._msg(text="그냥 잡담", is_command=False)

        result = await chat_service.handle_chat(msg)

        self.assertEqual(result, {"answer": ""})


class ThrottleNoticeTests(_ChatServiceTestCase):
    """allow_chat() itself is exercised for real against the tempdir boss DB;
    only its quota is pre-consumed so handle_chat's own call is the one that
    gets rejected (never falls through to the real, unmocked graph)."""

    async def test_first_throttled_command_in_a_window_gets_a_notice(self):
        settings.chat_per_min_limit = 1
        chat_service.allow_chat(self.ROOM_ID, 1)  # consume the window's single slot

        result = await chat_service.handle_chat(self._msg())

        self.assertEqual(result, {"answer": chat_service.THROTTLE_NOTICE})

    async def test_second_throttled_command_in_the_same_window_stays_silent(self):
        settings.chat_per_min_limit = 1
        chat_service.allow_chat(self.ROOM_ID, 1)

        await chat_service.handle_chat(self._msg())
        second = await chat_service.handle_chat(self._msg(text="!또"))

        self.assertEqual(second, {"answer": ""})

    def test_notice_resets_when_the_minute_window_changes(self):
        # Unit-level test of the throttle-notice helper itself, decoupled from
        # allow_chat()'s own (separately-imported) clock reference.
        self.assertEqual(chat_service._throttle_notice_once(self.ROOM_ID), chat_service.THROTTLE_NOTICE)
        self.assertEqual(chat_service._throttle_notice_once(self.ROOM_ID), "")

        with patch.object(chat_service, "now_kst", return_value=datetime.datetime(2030, 1, 1, 0, 0)):
            self.assertEqual(
                chat_service._throttle_notice_once(self.ROOM_ID), chat_service.THROTTLE_NOTICE
            )


if __name__ == "__main__":
    unittest.main()


class UnapprovedRoomTests(_ChatServiceTestCase):
    def _other(self, text, sender="손님"):
        return KakaoMsg(room_id=777, room="낯선방", msg=text, sender=sender, is_command=text.startswith("!"))

    async def test_commands_wait_for_approval(self):
        from app.services import room_access

        room_access._last_hint.clear()
        with patch.object(settings, "admin_senders", set()), patch.object(settings, "admin_room_id", 0), \
                patch.object(settings, "report_chat_id", 0):
            first = await chat_service.handle_chat(self._other("!보스매주 검마"))
            again = await chat_service.handle_chat(self._other("!기억"))
            request = await chat_service.handle_chat(self._other("!사용신청 우리방"))
        self.assertIn("!사용신청", first["answer"])
        self.assertEqual(again["answer"], "")  # hint only once a day
        self.assertIn("사용 신청을 보냈어요", request["answer"])

    async def test_admin_commands_still_work_outside_the_allowlist(self):
        with patch.object(settings, "admin_senders", {"관리자"}):
            out = await chat_service.handle_chat(self._other("!방목록", sender="관리자"))
        self.assertIn("없어요", out["answer"])
