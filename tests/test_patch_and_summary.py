import asyncio
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.boss.db import get_conn, init_schema
from app.boss.utils.week import KST
from app.chat_log import add_chat_log, init_chat_log_schema
from app.config import settings
from app.services import maple_watch as mw
from app.services import patch_notes as pn
from app.services import room_features as rf
from app.services import site
from app.services import summary_service as ss
from app.user_identity import record_alias

NOW = datetime(2026, 12, 2, 15, 0, tzinfo=KST)


class TempDbCase(unittest.TestCase):
    def setUp(self):
        self._old_db_url = settings.boss_db_url
        self._tmp = tempfile.TemporaryDirectory()
        settings.boss_db_url = f"sqlite:///{Path(self._tmp.name) / 'boss.db'}"
        init_schema()

    def tearDown(self):
        settings.boss_db_url = self._old_db_url
        self._tmp.cleanup()

    def outbox(self, room_id):
        with get_conn() as conn:
            return [r["message"] for r in conn.execute(
                "SELECT message FROM bot_outbox WHERE room_id=? ORDER BY id", (room_id,))]


class MapleImportantNoticeTests(TempDbCase):
    def test_classification(self):
        self.assertTrue(mw.is_important("notice-update", {"title": "클라이언트 1.2.421 업데이트 안내"}))
        self.assertTrue(mw.is_important("notice-event", {"title": "썬데이 메이플"}))
        self.assertTrue(mw.is_important("notice", {"title": "11/19(목) ver1.2.421 클라이언트 패치(4:00~10:00)"}))
        self.assertTrue(mw.is_important("notice", {"title": "12/4(금) 임시점검 안내"}))
        self.assertFalse(mw.is_important("notice", {"title": "11/26(목) 컬쳐랜드 결제서비스 점검 안내"}))
        self.assertFalse(mw.is_important("notice", {"title": "[점검완료] 11/19(목) 클라이언트 패치"}))
        self.assertFalse(mw.is_important("notice-event", {"title": "소라의 24시간 편의점"}))

    def test_patch_text_puts_table_of_contents_first(self):
        contents = ('<div class="se-table-of-contents"><ul><li>1. 이벤트</li><li>2. 신규 컨텐츠</li></ul></div>'
                    "<p>본문 &amp; 설명</p><script>x()</script>" + "<p>내용</p>" * 80)
        text = mw._patch_text(contents)
        self.assertTrue(text.startswith("[목차]"))
        self.assertIn("2. 신규 컨텐츠", text)
        self.assertIn("본문 & 설명", text)
        self.assertNotIn("x()", text)

    def test_minor_update_is_not_summarized(self):
        self.assertIsNone(asyncio.run(mw.summarize_update({"title": "클라이언트 1.2.419(5) 업데이트 안내", "notice_id": 1})))

    def test_important_only_rooms_skip_routine_notices(self):
        asyncio.run(mw.handle_maple_command(1, "a", "!메이플알림", ["켜기"]))
        asyncio.run(mw.handle_maple_command(2, "a", "!메이플알림", ["전체"]))
        lists = {
            "notice": {"notice": [{"notice_id": 1, "title": "결제서비스 점검 안내"}]},
            "notice-update": {"update_notice": [{"notice_id": 9, "title": "클라이언트 1.2.422 업데이트 안내"}]},
            "notice-event": {"event_notice": [{"notice_id": 5, "title": "썬데이 메이플"}]},
        }
        empty = {"notice": {"notice": []}, "notice-update": {"update_notice": []}, "notice-event": {"event_notice": []}}

        async def fake_get(endpoint, **_):
            return fake_get.data[endpoint]

        fake_get.data = empty
        with patch.object(settings, "nexon_api_key", "k"), \
                patch("app.tools.maplestory.nexon_get", side_effect=fake_get), \
                patch.object(mw, "summarize_update", AsyncMock(return_value="- 신규 보스 추가")):
            asyncio.run(mw.poll_notices())  # first run only marks what is already there
            fake_get.data = lists
            asyncio.run(mw.poll_notices())
        room1, room2 = self.outbox(1), self.outbox(2)
        self.assertEqual(len(room1), 2)
        self.assertTrue(any("업데이트" in m and "신규 보스 추가" in m for m in room1))
        self.assertTrue(any("썬데이 메이플" in m for m in room1))
        self.assertEqual(len(room2), 3)
        self.assertIn("중요 공지만", asyncio.run(mw.handle_maple_command(1, "a", "!메이플알림", [])))


class SundayMapleImageTests(TempDbCase):
    def test_first_image_reads_the_poster_src(self):
        html_ = '<p>x</p><img src="https://lwi.nexon.com/maplestory/2026/1122_sundaymaple/a.png" alt="" style="width:100%">'
        self.assertEqual(mw.first_image(html_), "https://lwi.nexon.com/maplestory/2026/1122_sundaymaple/a.png")
        self.assertIsNone(mw.first_image("<p>no image</p>"))

    def test_sunday_maple_notice_queues_its_image(self):
        asyncio.run(mw.handle_maple_command(1, "a", "!메이플알림", ["켜기"]))
        empty = {"notice": {"notice": []}, "notice-update": {"update_notice": []}, "notice-event": {"event_notice": []}}
        lists = dict(empty, **{"notice-event": {"event_notice": [
            {"notice_id": 5, "title": "썬데이 메이플"}, {"notice_id": 6, "title": "쇼케이스 라이브"}]}})
        details = {5: '<img src="https://lwi.nexon.com/sm.png">', 6: '<img src="https://lwi.nexon.com/show.png">'}

        async def fake_get(endpoint, **kw):
            if endpoint.endswith("/detail"):
                return {"contents": details[kw["notice_id"]]}
            return fake_get.data[endpoint]

        fake_get.data = empty
        with patch.object(settings, "nexon_api_key", "k"), \
                patch("app.tools.maplestory.nexon_get", side_effect=fake_get):
            asyncio.run(mw.poll_notices())
            fake_get.data = lists
            asyncio.run(mw.poll_notices())
        with get_conn() as conn:
            rows = {r["message"].splitlines()[0]: r["image_url"] for r in conn.execute(
                "SELECT message, image_url FROM bot_outbox WHERE room_id=1")}
        self.assertEqual(rows["[메이플 이벤트] 썬데이 메이플"], "https://lwi.nexon.com/sm.png")
        self.assertIsNone(rows["[메이플 이벤트] 쇼케이스 라이브"])


class PatchNoteTests(TempDbCase):
    def run_once(self, head="b" * 40, commits=None, note=None, hour=15, settled=True):
        # monotonic() can be small on a freshly booted CI machine, so count back from now.
        now = pn.time.monotonic()
        started = now - pn.SETTLE_SECONDS - 1 if settled else now
        with patch.object(pn, "head_sha", return_value=head), \
                patch.object(pn, "commits_between", return_value=commits), \
                patch.object(pn, "write_note", AsyncMock(return_value=note)) as wn:
            posted = asyncio.run(pn.maybe_announce(NOW.replace(hour=hour), started=started))
        return posted, wn

    def test_first_run_only_records_head(self):
        posted, wn = self.run_once(head="a" * 40)
        self.assertFalse(posted)
        self.assertEqual(pn.get_state("last_sha"), "a" * 40)
        wn.assert_not_called()

    def test_posts_to_opted_in_rooms_and_site(self):
        pn.set_state("last_sha", "a" * 40)
        pn.handle_patch_command(7, "!패치노트", ["켜기"])
        note = {"title": "놓친 대화 요약", "items": ["!요약 하면 놓친 대화를 요약해요."]}
        posted, _ = self.run_once(commits=[{"sha": "b1", "subject": "Add", "body": ""}], note=note)
        self.assertTrue(posted)
        self.assertEqual(pn.get_state("last_sha"), "b" * 40)
        msgs = self.outbox(7)
        self.assertEqual(len(msgs), 1)
        self.assertIn("[온반봇 업데이트] 놓친 대화 요약", msgs[0])
        self.assertIn("• !요약 하면", msgs[0])
        self.assertEqual(site.list_notices("업데이트")[0]["title"], "놓친 대화 요약")
        self.assertIn("최근 업데이트", pn.handle_patch_command(7, "!패치노트", []))

    def test_waits_for_settle_and_daytime(self):
        pn.set_state("last_sha", "a" * 40)
        self.assertFalse(self.run_once(settled=False)[0])
        self.assertFalse(self.run_once(hour=23)[0])
        self.assertEqual(pn.get_state("last_sha"), "a" * 40)  # still pending

    def test_nothing_user_facing_posts_nothing(self):
        pn.set_state("last_sha", "a" * 40)
        pn.handle_patch_command(7, "!패치노트", ["켜기"])
        posted, _ = self.run_once(commits=[{"sha": "b1", "subject": "Refactor", "body": ""}],
                                  note={"title": "", "items": []})
        self.assertFalse(posted)
        self.assertEqual(self.outbox(7), [])
        self.assertEqual(pn.get_state("last_sha"), "b" * 40)

    def test_parse_note(self):
        self.assertEqual(pn._parse_note('결과: {"title": "t", "items": ["a", " ", "b"]}'), {"title": "t", "items": ["a", "b"]})
        self.assertEqual(pn._parse_note("모르겠어"), {"title": "", "items": []})

    def test_commits_between_skips_marked_commits(self):
        with tempfile.TemporaryDirectory() as d:
            git = lambda *a: subprocess.run(["git", "-C", d, *a], check=True, capture_output=True, text=True).stdout
            git("init", "-q")
            git("config", "user.email", "t@t")
            git("config", "user.name", "t")
            for msg in ("base", "Add !요약", "Tidy logs\n\n[no patch note]", "Fix reminders"):
                git("commit", "-q", "--allow-empty", "-m", msg)
            shas = git("log", "--format=%H").split()
            with patch.object(pn, "REPO_DIR", Path(d)):
                commits = pn.commits_between(shas[-1], shas[0])
                self.assertEqual([c["subject"] for c in commits], ["Add !요약", "Fix reminders"])
                self.assertIsNone(pn.commits_between(shas[0], shas[-1]))  # not an ancestor


class MissedSummaryTests(TempDbCase):
    def setUp(self):
        super().setUp()
        init_chat_log_schema()

    def say(self, sender, text, hm):
        add_chat_log(1, sender, text, f"2026-12-02T{hm}:00")

    def test_since_last_message_across_nicknames(self):
        record_alias(1, 42, "철수 70.1", "2026-12-01T10:00:00")
        record_alias(1, 42, "철수 69.8", "2026-12-02T09:00:00")
        self.say("철수 70.1", "나 잠깐 나갔다 올게", "13:05")
        for i in range(6):
            self.say("영희", f"점심 메뉴 {i}", f"13:1{i}")
        with patch.object(ss, "now_kst", return_value=NOW):
            start, label = ss.missed_since_last(1, "철수 69.8", 42)
        self.assertEqual(label, "13:05 이후 놓친")
        self.assertTrue(start.startswith("2026-12-02T13:05"))

    def test_falls_back_when_little_was_missed(self):
        self.say("철수", "나 왔어", "14:50")
        self.say("영희", "ㅎㅇ", "14:51")
        with patch.object(ss, "now_kst", return_value=NOW):
            self.assertIsNone(ss.missed_since_last(1, "철수", None))
            self.assertIsNone(ss.missed_since_last(1, "처음 온 사람", None))

    def test_command_uses_missed_label(self):
        self.say("철수", "다녀올게", "13:00")
        for i in range(6):
            self.say("영희", f"대화 {i}", f"13:3{i}")
        resp = type("R", (), {"content": "- 점심 정함"})()
        with patch.object(ss, "now_kst", return_value=NOW), \
                patch.object(ss, "fact_extractor_llm") as llm, \
                patch("app.services.usage_service.record_message_usage"):
            llm.ainvoke = AsyncMock(return_value=resp)
            out = asyncio.run(ss.handle_summary_command(1, "!요약", [], "철수", None))
        self.assertTrue(out.startswith("[13:00 이후 놓친 대화 요약]"))




class RoomAccessTests(TempDbCase):
    def setUp(self):
        super().setUp()
        from app.services import room_access as ra

        self.ra = ra
        self._rooms = set(settings.allowed_rooms)
        self._report = settings.report_chat_id
        settings.report_chat_id = 900
        ra._last_hint.clear()

    def tearDown(self):
        settings.allowed_rooms.clear()
        settings.allowed_rooms.update(self._rooms)
        settings.report_chat_id = self._report
        super().tearDown()

    def admin(self):
        return patch("app.services.report_service.is_admin", side_effect=lambda room, sender: room == 900)

    def code_sent_to(self, room):
        msg = self.outbox(room)[-1]
        return msg.rsplit("!사용시작 ", 1)[1].strip()

    def test_open_chat_request_to_room_start(self):
        ra = self.ra
        out = ra.handle_access_command(31, "철수", "철수", "!사용신청", ["https://open.kakao.com/o/abc"])
        self.assertIn("#1", out)
        alert = self.outbox(900)[0]
        self.assertIn("open.kakao.com/o/abc", alert)
        self.assertIn("!방승인 1", alert)
        self.assertIn("이미 신청", ra.handle_access_command(31, "철수", "철수", "!사용신청", []))
        with self.admin():
            self.assertIn("관리자만", ra.handle_access_command(31, "철수", "철수", "!방승인", ["1"]))
            self.assertIn("대기", ra.handle_access_command(900, "", "나", "!방목록", []))
            self.assertIn("승인했어요", ra.handle_access_command(900, "", "나", "!방승인", ["1"]))
        self.assertNotIn(31, settings.allowed_rooms)  # the 1:1 chat itself is not approved
        self.assertIn("관리자가 곧", self.outbox(31)[-1])
        code = self.code_sent_to(31)
        self.assertIn("맞지 않", ra.start_room(55, "길드방", "000000" if code != "000000" else "111111"))
        self.assertIn("쓸 수 있게 됐어요", ra.handle_access_command(55, "길드방", "영희", "!사용시작", [code]))
        self.assertIn(55, settings.allowed_rooms)
        self.assertIn("맞지 않", ra.start_room(56, "다른방", code))  # one use only
        settings.allowed_rooms.discard(55)
        self.assertEqual(ra.load_approved_rooms(), 1)
        self.assertIn(55, settings.allowed_rooms)
        with self.admin():
            self.assertIn("해제", ra.handle_access_command(900, "", "나", "!방해제", ["55"]))
        self.assertNotIn(55, settings.allowed_rooms)

    def test_normal_group_chat_gets_friend_guide(self):
        ra = self.ra
        ra.request_access(31, "철수", "철수", "우리 길드방")
        with patch.object(settings, "bot_kakao_id", "onban"):
            ra.decide(1, approve=True)
        self.assertIn("친구로 추가", self.outbox(31)[-1])
        self.assertIn("onban", self.outbox(31)[-1])

    def test_code_expires(self):
        ra = self.ra
        ra.request_access(31, "철수", "철수", "")
        ra.decide(1, approve=True)
        code = self.code_sent_to(31)
        later = datetime(2030, 1, 1, tzinfo=KST)
        with patch.object(ra, "now_kst", return_value=later):
            self.assertIn("기간이 지났", ra.start_room(55, "길드방", code))

    def test_reject_and_pending_limit(self):
        ra = self.ra
        ra.request_access(1, "a", "x", "")
        self.assertIn("거절", ra.decide(1, approve=False))
        self.assertIn("승인되지 않았어요", self.outbox(1)[-1])
        self.assertIn("거절됐어요", ra.request_access(1, "a", "x", ""))
        for room in range(10, 10 + ra.MAX_PENDING):
            ra.request_access(room, "r", "x", "")
        self.assertIn("밀려", ra.request_access(99, "r", "x", ""))

    def test_hint_once_a_day(self):
        self.assertIn("!사용신청", self.ra.unapproved_hint(77))
        self.assertEqual(self.ra.unapproved_hint(77), "")


if __name__ == "__main__":
    unittest.main()
