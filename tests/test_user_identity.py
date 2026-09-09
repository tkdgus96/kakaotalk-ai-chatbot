"""Stable user identity: nickname history + rename-proof per-user fact lookup.

Offline only — the Chroma parts use an ephemeral in-memory collection with
hand-fed embedding vectors, so no OpenAI/network call happens.
"""

import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import chromadb

from app.boss.db import get_conn, init_schema
from app.config import settings
from app.services import memory_service as ms
from app.user_identity import (
    _shared_nicknames,
    fact_keys,
    fact_where,
    fact_where_for_delete,
    find_user_id,
    get_aliases,
    record_alias,
)

NOW = "2026-08-22T10:00:00"
LATER = "2026-09-09T10:00:00"

OLD_NICK = "(진)욕안하는다이어트맨(69.89)"
NEW_NICK = "(진)욕안하는다이어트맨(69.25)"
USER_ID = 1234567890


class _TempDbTestCase(unittest.TestCase):
    def setUp(self):
        self._old_db_url = settings.boss_db_url
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'identity.db'}"
        init_schema()

    def tearDown(self):
        settings.boss_db_url = self._old_db_url
        self._tmp.cleanup()


class AliasHistoryTests(_TempDbTestCase):
    def test_records_each_nickname_and_refreshes_last_seen(self):
        record_alias(1, USER_ID, OLD_NICK, NOW)
        record_alias(1, USER_ID, NEW_NICK, LATER)
        record_alias(1, USER_ID, NEW_NICK, "2026-09-10T10:00:00")

        # Most recent nickname first — the current name leads the alias list.
        self.assertEqual(get_aliases(1, USER_ID), [NEW_NICK, OLD_NICK])
        with get_conn() as conn:
            row = conn.execute(
                "SELECT first_seen, last_seen FROM user_alias WHERE sender=?", (NEW_NICK,)
            ).fetchone()
        self.assertEqual(row["first_seen"], LATER)
        self.assertEqual(row["last_seen"], "2026-09-10T10:00:00")

    def test_without_user_id_nothing_is_recorded(self):
        record_alias(1, None, OLD_NICK, NOW)

        with get_conn() as conn:
            count = conn.execute("SELECT COUNT(*) c FROM user_alias").fetchone()["c"]
        self.assertEqual(count, 0)
        self.assertEqual(get_aliases(1, None), [])

    def test_aliases_and_reverse_lookup_are_per_room(self):
        record_alias(1, USER_ID, OLD_NICK, NOW)

        self.assertEqual(find_user_id(1, OLD_NICK), USER_ID)
        self.assertIsNone(find_user_id(2, OLD_NICK))
        self.assertIsNone(find_user_id(1, "모르는닉"))
        self.assertEqual(get_aliases(2, USER_ID), [])


class FactWhereTests(_TempDbTestCase):
    def test_without_user_id_keeps_the_legacy_filter(self):
        self.assertEqual(
            fact_where(1, OLD_NICK, None),
            {"$and": [{"room_id": "1"}, {"sender": OLD_NICK}]},
        )

    def test_with_user_id_matches_user_key_or_any_alias(self):
        record_alias(1, USER_ID, OLD_NICK, NOW)
        record_alias(1, USER_ID, NEW_NICK, LATER)

        self.assertEqual(fact_keys(1, NEW_NICK, USER_ID), [NEW_NICK, OLD_NICK])
        self.assertEqual(
            fact_where(1, NEW_NICK, USER_ID),
            {
                "$and": [
                    {"room_id": "1"},
                    {"$or": [{"user_key": str(USER_ID)}, {"sender": {"$in": [NEW_NICK, OLD_NICK]}}]},
                ]
            },
        )

    def test_current_sender_included_even_with_empty_alias_history(self):
        self.assertEqual(fact_keys(1, NEW_NICK, USER_ID), [NEW_NICK])
        self.assertEqual(
            fact_where(1, NEW_NICK, USER_ID),
            {
                "$and": [
                    {"room_id": "1"},
                    {"$or": [{"user_key": str(USER_ID)}, {"sender": {"$in": [NEW_NICK]}}]},
                ]
            },
        )


class RenamedUserFactLookupTests(_TempDbTestCase):
    """The regression this whole change exists for: facts stored under a
    nickname must stay reachable after the member renames themselves."""

    def setUp(self):
        super().setUp()
        # EphemeralClient shares one in-process system, so give every test its
        # own collection name instead of leaking state between tests.
        client = chromadb.EphemeralClient()
        self.collection = client.create_collection(
            f"user_profile_test_{uuid.uuid4().hex}", embedding_function=None
        )
        self.collection.add(
            ids=["legacy-1", "legacy-2", "other-1", "new-1"],
            documents=[
                "[제약] 채식주의자다",
                "[비선호] 밀가루를 먹지 않는다",
                "[선호] 짬뽕을 좋아함",
                "[신상] 서울에 산다",
            ],
            embeddings=[[0.1, 0.2], [0.2, 0.1], [0.3, 0.3], [0.4, 0.4]],
            metadatas=[
                {"room_id": "1", "sender": OLD_NICK},  # pre-user_id fact
                {"room_id": "1", "sender": OLD_NICK},
                {"room_id": "1", "sender": "다른사람(73)"},
                # Written after this change: identity carries in user_key, so it
                # is reachable even under a nickname nobody has recorded yet.
                {"room_id": "1", "sender": "이후에또개명(68)", "user_key": str(USER_ID)},
            ],
        )
        self.store = SimpleNamespace(_collection=self.collection)

    def _load(self, sender, user_id):
        from app.graph import _load_user_facts

        with patch("app.graph.user_profile_store", self.store):
            return _load_user_facts(1, sender, user_id)

    def test_facts_stored_under_the_old_nickname_are_recovered(self):
        record_alias(1, USER_ID, OLD_NICK, NOW)
        record_alias(1, USER_ID, NEW_NICK, LATER)

        facts = self._load(NEW_NICK, USER_ID)

        self.assertIn("[제약] 채식주의자다", facts)
        self.assertIn("[비선호] 밀가루를 먹지 않는다", facts)
        self.assertIn("[신상] 서울에 산다", facts)  # matched by user_key
        self.assertNotIn("[선호] 짬뽕을 좋아함", facts)  # another member's fact

    def test_without_user_id_only_the_current_nickname_matches(self):
        record_alias(1, USER_ID, OLD_NICK, NOW)

        # Legacy POST /chat + playground path: unchanged behaviour.
        self.assertEqual(self._load(NEW_NICK, None), [])
        self.assertEqual(len(self._load(OLD_NICK, None)), 2)

    def test_member_named_in_a_question_is_resolved_through_the_alias_table(self):
        from app.graph import _load_member_facts

        record_alias(1, USER_ID, OLD_NICK, NOW)
        record_alias(1, USER_ID, NEW_NICK, LATER)

        with patch("app.graph.user_profile_store", self.store):
            # Someone asks about the member using their *old* name.
            facts = _load_member_facts(1, OLD_NICK)
            unknown = _load_member_facts(1, "존재하지않는닉")

        self.assertIn("[신상] 서울에 산다", facts)
        self.assertEqual(unknown, [])

    def test_memory_command_lists_facts_after_rename(self):
        record_alias(1, USER_ID, OLD_NICK, NOW)
        record_alias(1, USER_ID, NEW_NICK, LATER)

        with patch("app.services.memory_service.user_profile_store", self.store):
            answer = ms.handle_memory_command(1, NEW_NICK, "!기억", [], USER_ID)
            legacy_answer = ms.handle_memory_command(1, NEW_NICK, "!기억", [])

        self.assertIn("채식주의자다", answer)
        self.assertIn("저장된 기억이 없어", legacy_answer)


class OptOutSurvivesRenameTests(_TempDbTestCase):
    def test_optout_follows_the_user_id_not_the_nickname(self):
        ms.set_optout(1, OLD_NICK, True, USER_ID)

        self.assertTrue(ms.is_opted_out(1, NEW_NICK, USER_ID))
        # Nickname-only callers (legacy bridge) still see the old semantics.
        self.assertFalse(ms.is_opted_out(1, NEW_NICK))
        self.assertTrue(ms.is_opted_out(1, OLD_NICK))
        self.assertFalse(ms.is_opted_out(1, NEW_NICK, USER_ID + 1))

    def test_optout_can_be_cleared_under_the_new_nickname(self):
        ms.set_optout(1, OLD_NICK, True, USER_ID)
        ms.set_optout(1, NEW_NICK, False, USER_ID)

        self.assertFalse(ms.is_opted_out(1, NEW_NICK, USER_ID))
        self.assertFalse(ms.is_opted_out(1, OLD_NICK, USER_ID))


class ChatServiceWiringTests(unittest.IsolatedAsyncioTestCase):
    """The webhook's user_id has to actually reach the alias table."""

    def setUp(self):
        self._old_db_url = settings.boss_db_url
        self._old_rooms = settings.allowed_rooms
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'identity.db'}"
        # Empty allowlist: handle_chat returns right after the alias record, so
        # the test never reaches the LLM/history path.
        settings.allowed_rooms = set()
        init_schema()

    def tearDown(self):
        settings.boss_db_url = self._old_db_url
        settings.allowed_rooms = self._old_rooms
        self._tmp.cleanup()

    async def _handle(self, **kwargs):
        from app.models import KakaoMsg
        from app.services.chat_service import handle_chat

        await handle_chat(
            KakaoMsg(room_id=1, room="온기방", msg="안녕", sender=NEW_NICK, is_command=False, **kwargs)
        )

    async def test_inbound_message_records_the_current_nickname(self):
        await self._handle(user_id=USER_ID)

        self.assertEqual(get_aliases(1, USER_ID), [NEW_NICK])

    async def test_legacy_payload_without_user_id_records_nothing(self):
        await self._handle()

        with get_conn() as conn:
            count = conn.execute("SELECT COUNT(*) c FROM user_alias").fetchone()["c"]
        self.assertEqual(count, 0)


class FactStorageMetadataTests(unittest.IsolatedAsyncioTestCase):
    """New facts must carry user_key while keeping sender for display."""

    class _FakeExtractor:
        def __init__(self, content: str):
            self.content = content

        async def ainvoke(self, _messages):
            return SimpleNamespace(content=self.content)

    async def _store(self, user_id):
        fake_llm = self._FakeExtractor('{"facts":[{"type":"제약","text":"채식주의자다"}]}')
        from app.graph import _extract_and_store_user_facts

        with patch("app.graph.user_profile_store.similarity_search", return_value=[]), patch(
            "app.graph.fact_extractor_llm", fake_llm
        ), patch("app.graph.user_profile_store.add_documents") as add_documents:
            await _extract_and_store_user_facts(
                "나 채식주의자야",
                room_id=1,
                sender=NEW_NICK,
                now=LATER,
                user_id=user_id,
            )
        add_documents.assert_called_once()
        return add_documents.call_args[0][0][0].metadata

    async def test_user_key_added_when_user_id_is_known(self):
        meta = await self._store(USER_ID)

        self.assertEqual(meta["user_key"], str(USER_ID))
        self.assertEqual(meta["sender"], NEW_NICK)

    async def test_no_user_key_without_user_id(self):
        meta = await self._store(None)

        self.assertNotIn("user_key", meta)
        self.assertEqual(meta["sender"], NEW_NICK)


class BackfillHeuristicTests(unittest.TestCase):
    """The backfill script's guess: same nickname minus the weight suffix."""

    def test_strips_weight_suffixes(self):
        from scripts.backfill_user_alias import base_nickname

        self.assertEqual(base_nickname("곧 유부남(79.76)"), "곧 유부남")
        self.assertEqual(base_nickname("곧 유부남(71.75)"), "곧 유부남")
        self.assertEqual(base_nickname("차에 커피쏟은 멍청이(73)"), "차에 커피쏟은 멍청이")
        self.assertEqual(base_nickname("우울한청년 69.5kg"), "우울한청년")
        self.assertEqual(base_nickname("다이어터[68.2]"), "다이어터")

    def test_keeps_names_without_a_weight_suffix(self):
        from scripts.backfill_user_alias import base_nickname

        self.assertEqual(base_nickname("김상현"), "김상현")
        self.assertEqual(base_nickname("온반봇"), "온반봇")
        # The leading "(진)" is part of the name, not a weight.
        self.assertEqual(base_nickname("(진)욕안하는다이어트맨"), "(진)욕안하는다이어트맨")
        self.assertEqual(base_nickname(OLD_NICK), "(진)욕안하는다이어트맨")


class SharedNicknameSafetyTests(_TempDbTestCase):
    """Regression coverage for the nickname-reuse leak/destroy bug: a nickname
    that two different user_ids have worn in the same room must stop being
    identity evidence, and deletes must never use it at all.

    Scenario: X wrote a fact while going by "온반" before `user_key` existed
    (no user_key on that fact). X later renamed away. Much later, an unrelated
    person Y (user_id=99999) renamed *into* "온반". Naively OR-ing "온반" into
    Y's fact filter (the pre-fix behaviour) surfaces X's fact on read and lets
    Y's `!기억삭제` destroy it.
    """

    ROOM = 1
    SHARED_NICK = "온반"
    X_ID = 1111111
    X_NEW_NICK = "엑스새닉네임"
    Y_ID = 99999

    def setUp(self):
        super().setUp()
        # X wore the shared nickname first, then renamed away from it.
        record_alias(self.ROOM, self.X_ID, self.SHARED_NICK, "2026-01-01T00:00:00")
        record_alias(self.ROOM, self.X_ID, self.X_NEW_NICK, "2026-02-01T00:00:00")
        # Y later renamed into the same nickname string, unrelated to X.
        record_alias(self.ROOM, self.Y_ID, self.SHARED_NICK, "2026-03-01T00:00:00")

        client = chromadb.EphemeralClient()
        self.collection = client.create_collection(
            f"shared_nick_test_{uuid.uuid4().hex}", embedding_function=None
        )
        self.collection.add(
            ids=["x-legacy-1", "y-fact-1", "x-newnick-1"],
            documents=[
                "[신상] X의 비밀: 연봉 정보",
                "[선호] Y는 매운거 좋아",
                "[제약] X는 새 닉네임에서도 채식",
            ],
            embeddings=[[0.1, 0.1], [0.2, 0.2], [0.3, 0.3]],
            metadatas=[
                # X's pre-user_key fact, stored only under the now-shared nickname.
                {"room_id": "1", "sender": self.SHARED_NICK},
                # Y's fact under the same nickname string, but tagged with Y's user_key.
                {"room_id": "1", "sender": self.SHARED_NICK, "user_key": str(self.Y_ID)},
                # X's fact under X's current (non-shared) nickname.
                {"room_id": "1", "sender": self.X_NEW_NICK, "user_key": str(self.X_ID)},
            ],
        )
        self.store = SimpleNamespace(_collection=self.collection)

    def _get(self, where):
        res = self.collection.get(where=where)
        return res.get("documents", [])

    # (a) leak blocked -------------------------------------------------
    def test_reads_never_leak_the_other_owner_of_a_shared_nickname(self):
        docs = self._get(fact_where(self.ROOM, self.SHARED_NICK, self.Y_ID))

        self.assertIn("[선호] Y는 매운거 좋아", docs)
        self.assertNotIn("[신상] X의 비밀: 연봉 정보", docs)

    def test_shared_nickname_is_excluded_from_fact_keys_even_as_current_sender(self):
        # Y's own alias list is just the shared nickname; it must not survive
        # into the OR clause, so only the user_key branch remains useful.
        self.assertEqual(fact_keys(self.ROOM, self.SHARED_NICK, self.Y_ID), [])

    # (b) rename recall preserved for the *unshared* case ---------------
    def test_unshared_rename_recall_is_unaffected(self):
        w_id = 4242
        old_nick, new_nick = "옛날닉", "새닉네임"
        record_alias(self.ROOM, w_id, old_nick, "2026-01-01T00:00:00")
        record_alias(self.ROOM, w_id, new_nick, "2026-04-01T00:00:00")
        self.collection.add(
            ids=["w-legacy-1"],
            documents=["[제약] W는 갑각류 알레르기"],
            embeddings=[[0.4, 0.4]],
            metadatas=[{"room_id": "1", "sender": old_nick}],
        )

        docs = self._get(fact_where(self.ROOM, new_nick, w_id))

        self.assertIn("[제약] W는 갑각류 알레르기", docs)

    # (c) delete conservatism --------------------------------------------
    def test_delete_by_user_key_never_touches_the_shared_nickname_owner(self):
        from app.services import memory_service as ms

        with patch("app.services.memory_service.user_profile_store", self.store):
            n = ms._delete_my_facts(self.ROOM, self.SHARED_NICK, None, self.Y_ID)

        remaining_ids = set(self.collection.get()["ids"])
        self.assertEqual(n, 1)  # only Y's own fact
        self.assertIn("x-legacy-1", remaining_ids)  # X's fact survives
        self.assertIn("x-newnick-1", remaining_ids)  # unrelated fact survives
        self.assertNotIn("y-fact-1", remaining_ids)  # Y's own fact is gone

    def test_forget_tool_delete_filter_is_user_key_only_for_a_shared_nickname(self):
        # fact_where_for_delete must never OR in the shared nickname, even
        # though fact_where (read side) still would exclude it too -- this
        # asserts the delete filter's shape directly, independent of that.
        self.assertEqual(
            fact_where_for_delete(self.ROOM, self.SHARED_NICK, self.Y_ID),
            {"$and": [{"room_id": "1"}, {"user_key": str(self.Y_ID)}]},
        )

    # (d) ambiguous reverse lookup ---------------------------------------
    def test_find_user_id_refuses_to_guess_for_a_shared_nickname(self):
        self.assertIsNone(find_user_id(self.ROOM, self.SHARED_NICK))
        # Unshared nicknames still resolve normally.
        self.assertEqual(find_user_id(self.ROOM, self.X_NEW_NICK), self.X_ID)

    # (e) legacy (no user_id) path is untouched ---------------------------
    def test_legacy_path_ignores_shared_nickname_detection_entirely(self):
        self.assertEqual(
            fact_where(self.ROOM, self.SHARED_NICK, None),
            {"$and": [{"room_id": "1"}, {"sender": self.SHARED_NICK}]},
        )
        self.assertEqual(
            fact_where_for_delete(self.ROOM, self.SHARED_NICK, None),
            {"$and": [{"room_id": "1"}, {"sender": self.SHARED_NICK}]},
        )
        docs = self._get(fact_where(self.ROOM, self.SHARED_NICK, None))
        # Old nickname-only behaviour: matches by sender alone, so it *does*
        # see X's legacy fact -- unchanged from before this fix, since there
        # is no user_id to protect here.
        self.assertIn("[신상] X의 비밀: 연봉 정보", docs)


class FindUserIdAmbiguityUnitTests(_TempDbTestCase):
    """`_shared_nicknames` / `find_user_id` in isolation, without Chroma."""

    def test_shared_nicknames_requires_more_than_one_distinct_user_id(self):
        record_alias(1, 1, "닉네임", NOW)
        self.assertEqual(_shared_nicknames(1, ["닉네임"]), set())

        record_alias(1, 2, "닉네임", LATER)
        self.assertEqual(_shared_nicknames(1, ["닉네임"]), {"닉네임"})

    def test_shared_nicknames_is_scoped_per_room(self):
        record_alias(1, 1, "닉네임", NOW)
        record_alias(2, 2, "닉네임", LATER)

        self.assertEqual(_shared_nicknames(1, ["닉네임"]), set())
        self.assertEqual(_shared_nicknames(2, ["닉네임"]), set())

    def test_empty_candidate_list_short_circuits(self):
        self.assertEqual(_shared_nicknames(1, []), set())


if __name__ == "__main__":
    unittest.main()
