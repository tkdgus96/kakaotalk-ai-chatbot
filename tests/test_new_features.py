import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from app.boss.db import get_conn, init_schema
from app.boss.utils.week import KST
from app.config import settings
from app.services import condition_alerts as ca
from app.services import dutch_pay as dp
from app.services import maple_power as mp
from app.services import maple_watch as mw
from app.services import plan_detect as pd
from app.services import room_features as rf
from app.services.watchers import FeatureWatcher
from app.tools import reminder as rem
from app.tools.deep_research import parse_queries

NOW = datetime(2026, 12, 1, 16, 0, tzinfo=KST)  # Tuesday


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
            return [dict(r) for r in conn.execute(
                "SELECT * FROM bot_outbox WHERE room_id=? AND status='PENDING' ORDER BY id", (room_id,))]


class ReminderParseTests(unittest.TestCase):
    def parse(self, text, now=NOW):
        with patch.object(rem, "now_kst", return_value=now):
            return rem._parse_when(text)

    def test_relative_and_absolute_days(self):
        self.assertEqual(self.parse("내일 오후 3시"), datetime(2026, 12, 2, 15, 0, tzinfo=KST))
        self.assertEqual(self.parse("토요일 19:00"), datetime(2026, 12, 5, 19, 0, tzinfo=KST))
        self.assertEqual(self.parse("다음주 월요일 오전 10시"), datetime(2026, 12, 7, 10, 0, tzinfo=KST))
        self.assertEqual(self.parse("12월 5일 10시 반"), datetime(2026, 12, 5, 10, 30, tzinfo=KST))
        self.assertEqual(self.parse("30분 뒤"), NOW + timedelta(minutes=30))
        # Slash dates, as the bot's own "[약속 알림]" writes them (was read as today).
        self.assertEqual(self.parse("12/5(토) 18:00"), datetime(2026, 12, 5, 18, 0, tzinfo=KST))
        self.assertEqual(self.parse("1/3 오전 9시"), datetime(2027, 1, 3, 9, 0, tzinfo=KST))

    def test_ambiguous_hours(self):
        self.assertEqual(self.parse("3시"), datetime(2026, 12, 2, 15, 0, tzinfo=KST))  # 3pm passed -> tomorrow
        self.assertEqual(self.parse("오전 3시"), datetime(2026, 12, 2, 3, 0, tzinfo=KST))
        self.assertEqual(self.parse("저녁 7시"), datetime(2026, 12, 1, 19, 0, tzinfo=KST))
        self.assertEqual(self.parse("9시 30분"), datetime(2026, 12, 1, 21, 30, tzinfo=KST))
        self.assertIsNone(self.parse("언젠가"))


class ReminderRoomTests(TempDbCase):
    async def _create(self):
        return await rem.create_reminder.ainvoke(
            {"message": "회의", "when": "내일 3시"}, config={"configurable": {"room_id": 77}})

    def test_reminder_goes_to_the_current_room_and_cancel_is_room_scoped(self):
        import asyncio

        answer = asyncio.run(self._create())
        self.assertIn("리마인더 #", answer)
        rows = self.outbox(77)
        self.assertEqual(len(rows), 1)
        other = asyncio.run(rem.cancel_reminder.ainvoke(
            {"reminder_id": rows[0]["id"]}, config={"configurable": {"room_id": 78}}))
        self.assertIn("찾지 못했습니다", other)
        mine = asyncio.run(rem.cancel_reminder.ainvoke(
            {"reminder_id": rows[0]["id"]}, config={"configurable": {"room_id": 77}}))
        self.assertIn("취소했습니다", mine)


class PlanDetectTests(TempDbCase):
    def test_candidates_and_affirmatives(self):
        self.assertTrue(pd.is_candidate("토요일 7시 강남에서 보자"))
        self.assertTrue(pd.is_candidate("내일 점심 같이 먹을까"))
        self.assertFalse(pd.is_candidate("ㅋㅋㅋ 웃기다"))
        self.assertTrue(pd.is_affirmative("응"))
        self.assertTrue(pd.is_affirmative("ㅇㅇ 부탁"))
        self.assertFalse(pd.is_affirmative("아니"))

    def parse(self, payload):
        with patch.object(rem, "now_kst", return_value=NOW):
            return pd.parse_plan(json.dumps(payload, ensure_ascii=False), NOW)

    def test_date_is_resolved_in_code(self):
        plan = self.parse({"is_plan": True, "title": "강남 모임", "when": "토요일 7시", "confidence": 0.9})
        self.assertEqual(plan["when"], datetime(2026, 12, 5, 19, 0, tzinfo=KST))  # social -> evening
        lunch = self.parse({"is_plan": True, "title": "점심", "when": "내일 점심", "confidence": 0.9})
        self.assertEqual(lunch["when"], datetime(2026, 12, 2, 12, 0, tzinfo=KST))
        self.assertIsNone(self.parse({"is_plan": False, "title": "x", "when": "내일", "confidence": 0.9}))
        self.assertIsNone(self.parse({"is_plan": True, "title": "x", "when": "토요일 7시", "confidence": 0.3}))

    def test_remind_lead_time(self):
        when = datetime(2026, 12, 5, 19, 0, tzinfo=KST)
        self.assertEqual(pd.remind_at(when, True, NOW), when - timedelta(hours=1))
        soon = NOW + timedelta(minutes=50)
        self.assertEqual(pd.remind_at(soon, True, NOW), soon - timedelta(minutes=30))

    def test_suggest_then_accept_registers_once(self):
        import asyncio

        rf.set_feature(5, rf.PLAN_DETECT, True)
        reply = MagicMock(content='{"is_plan": true, "title": "강남 모임", "when": "토요일 저녁 7시", "confidence": 0.9}')
        with patch.object(pd, "light_llm") as llm, patch.object(pd, "now_kst", return_value=NOW), \
                patch.object(rem, "now_kst", return_value=NOW):
            llm.ainvoke = AsyncMock(return_value=reply)
            suggestion = asyncio.run(pd.maybe_suggest(5, "철수", "토요일 7시 강남에서 보자"))
            self.assertIn("[약속 알림 #1]", suggestion)
            self.assertIn("12/05(토) 19:00", suggestion)
            self.assertIn("등록했어요", pd.accept(5, suggestion, "응"))
            self.assertIn("이미 등록", pd.accept(5, suggestion, "응"))
            self.assertIsNone(pd.accept(5, suggestion, "아니"))
        self.assertEqual(len(self.outbox(5)), 1)

    def test_disabled_room_is_ignored(self):
        import asyncio

        with patch.object(pd, "light_llm") as llm:
            llm.ainvoke = AsyncMock()
            self.assertIsNone(asyncio.run(pd.maybe_suggest(6, "a", "토요일 7시 보자")))
            llm.ainvoke.assert_not_called()


class ConditionAlertTests(TempDbCase):
    def test_stock_alert_fires_once(self):
        import asyncio

        alert_id = ca.add_alert(9, "a", "stock", "005930", "삼성전자", ">=", 200000.0,
                                expires_at=NOW + timedelta(days=30))
        quote = {"symbol": "005930", "name": "삼성전자", "price": 199000.0, "currency": "KRW"}
        with patch.object(ca, "stock_quote", AsyncMock(return_value=quote)):
            self.assertEqual(asyncio.run(ca.check_stock_alerts(NOW)), 0)
            quote["price"] = 201000.0
            self.assertEqual(asyncio.run(ca.check_stock_alerts(NOW)), 1)
            self.assertEqual(asyncio.run(ca.check_stock_alerts(NOW)), 0)
        self.assertEqual(len(self.outbox(9)), 1)
        self.assertFalse(ca.list_alerts(9))
        self.assertFalse(ca.cancel_alert(9, alert_id))

    def test_rain_summary_and_schedule(self):
        start = datetime(2026, 12, 2, 7, 0, tzinfo=KST)
        slots = [
            {"dt": int((start + timedelta(hours=3)).timestamp()), "pop": 0.2, "weather": [{"main": "Clouds"}]},
            {"dt": int((start + timedelta(hours=9)).timestamp()), "pop": 0.4, "weather": [{"main": "Rain", "description": "비"}]},
        ]
        best = ca.summarize_rain(slots, start)
        self.assertEqual((best["pop"], best["at"].hour), (1.0, 16))
        alert = {"check_hour": 7, "created_at": datetime(2026, 12, 1, 22, 0, tzinfo=KST).isoformat(), "last_checked_at": None}
        self.assertFalse(ca.rain_due(alert, datetime(2026, 12, 2, 6, 59, tzinfo=KST)))
        self.assertTrue(ca.rain_due(alert, datetime(2026, 12, 2, 7, 0, tzinfo=KST)))
        same_day = dict(alert, created_at=datetime(2026, 12, 2, 8, 0, tzinfo=KST).isoformat())
        self.assertFalse(ca.rain_due(same_day, datetime(2026, 12, 2, 9, 0, tzinfo=KST)))

    def test_one_shot_rain_alert(self):
        import asyncio

        ca.add_alert(10, "a", "rain", "서울", "서울", check_hour=7)
        with patch.object(ca, "rain_forecast", AsyncMock(return_value={"pop": 0.8, "at": None, "desc": "비"})):
            day = datetime.now(KST).replace(hour=8, minute=0) + timedelta(days=1)
            self.assertEqual(asyncio.run(ca.check_rain_alerts(day)), 1)
            self.assertEqual(asyncio.run(ca.check_rain_alerts(day + timedelta(days=1))), 0)
        self.assertEqual(len(self.outbox(10)), 1)


class DutchPayTests(TempDbCase):
    def test_split_and_track(self):
        self.assertEqual(dp.split_amount(100000, 3), 33340)
        self.assertEqual(dp.parse_receipt('{"is_receipt": true, "store": "교촌", "total": "54,000원"}'),
                         {"store": "교촌", "total": 54000})
        self.assertIsNone(dp.parse_receipt('{"is_receipt": false, "total": 0}'))
        bill = dp.create_bill(3, "철수", "치킨", 54000, "철수", ["영희", "민수"])
        self.assertEqual((bill["per_person"], bill["members"][0]), (18000, "철수"))
        self.assertIn("아직 안 보낸 사람: 민수", dp.mark_paid(3, bill["id"], ["영희"]))
        self.assertIn("모두 정산 완료", dp.mark_paid(3, bill["id"], ["민수"]))
        self.assertIn("남은 더치페이가 없어요", dp.list_open(3))


class MapleWatchTests(TempDbCase):
    def test_first_poll_marks_seen(self):
        items = [{"notice_id": 2, "title": "b"}, {"notice_id": 1, "title": "a"}]
        self.assertEqual(mw.new_notices("notice", items), [])
        fresh = [{"notice_id": 3, "title": "c"}] + items
        self.assertEqual([i["notice_id"] for i in mw.new_notices("notice", fresh)], [3])
        self.assertEqual(mw.new_notices("notice", fresh), [])

    def test_ending_events_and_boss_rows(self):
        items = [
            {"title": "곧 끝", "date_event_end": (NOW + timedelta(days=1)).isoformat()},
            {"title": "멀었음", "date_event_end": (NOW + timedelta(days=10)).isoformat()},
            {"title": "끝남", "date_event_end": (NOW - timedelta(days=1)).isoformat()},
        ]
        self.assertEqual([i["title"] for i in mw.ending_events(items, NOW)], ["곧 끝"])
        state = {"character_name": "온반", "character_level": 295, "weekly_boss_clear_count": 6,
                 "weekly_boss_clear_limit_count": 12, "boss_contents": [
                     {"content_name": "스우", "difficulty": "hard", "cycle": "bossWeekly",
                      "registration_flag": "true", "complete_flag": "false"},
                     {"content_name": "윌", "difficulty": "hard", "cycle": "bossWeekly",
                      "registration_flag": "true", "complete_flag": "true"},
                     {"content_name": "자쿰", "difficulty": "easy", "cycle": "bossDaily",
                      "registration_flag": "true", "complete_flag": "false"}]}
        self.assertEqual(mw.remaining_bosses(state)["left"], ["스우(하드)"])
        self.assertEqual(mw.remaining_bosses(state)["done"], ["윌(하드)"])

    def test_commands(self):
        import asyncio

        answer = asyncio.run(mw.handle_maple_command(4, "a", "!메이플알림", ["켜기"]))
        self.assertIn("알림", answer)
        self.assertEqual(rf.rooms_with(rf.MAPLE_NOTICE), [4])
        with patch.object(settings, "admin_senders", set()), patch.object(settings, "admin_room_id", 0), \
                patch.object(settings, "maple_key_secret", ""):
            denied = asyncio.run(mw.handle_maple_command(4, "a", "!내보스", [], 11))
            no_id = asyncio.run(mw.handle_maple_command(4, "a", "!내보스", []))
        self.assertIn("MAPLE_KEY_SECRET", denied)
        self.assertIn("사용자 정보를 확인할 수 없어서", no_id)


class RoomFeatureTests(TempDbCase):
    def test_post_dedup(self):
        self.assertTrue(rf.post_to_room(1, "hi", dedup_key="k"))
        self.assertFalse(rf.post_to_room(1, "hi", dedup_key="k"))
        self.assertEqual(len(self.outbox(1)), 1)


class WatcherTests(unittest.TestCase):
    def test_once_a_day(self):
        w = FeatureWatcher()
        self.assertTrue(w._once_a_day("events", "2026-12-01"))
        self.assertFalse(w._once_a_day("events", "2026-12-01"))
        self.assertTrue(w._once_a_day("events", "2026-12-02"))


class MaplePowerExtrasTests(unittest.TestCase):
    def docs(self):
        weapon = {"item_name": "낡은 검", "item_equipment_slot": "무기", "item_total_option": {"attack_power": "100"}}
        hat = {"item_name": "모자", "item_equipment_slot": "모자", "item_total_option": {"attack_power": "100"}}
        return {
            "character/basic": {"character_class": "히어로", "character_level": 270},
            "character/stat": {"final_stat": [{"stat_name": "전투력", "stat_value": "10810"},
                                               {"stat_name": "AP 배분 STR", "stat_value": "1000"},
                                               {"stat_name": "AP 배분 DEX", "stat_value": "4"}]},
            "character/item-equipment": {"preset_no": 1, "item_equipment": [weapon, hat],
                                         "item_equipment_preset_1": [weapon, hat]},
        }

    def test_what_if_add_and_drop(self):
        r = mp.what_if(self.docs(), add=["보스 몬스터 데미지 +100%"], set_table={})
        self.assertAlmostEqual(r.change_pct, 100.0, delta=0.1)
        r = mp.what_if(self.docs(), drop_slot="모자", set_table={})
        self.assertAlmostEqual(r.change_pct, -50.0, delta=0.1)
        self.assertEqual(r.removed_items, ["모자"])

    def test_equivalents(self):
        eq = mp.stat_equivalents(self.docs(), set_table={})
        rows = {label: (fixed, scaled) for label, fixed, scaled, _ in eq["rows"]}
        self.assertEqual(eq["unit"], "STR")
        # attack 200 total: +1 attack = +0.5% power; main 1000: +1 main stat = 4/4004 ~ 0.1%
        self.assertAlmostEqual(rows["공격력(마력) +1"][0], 4004 / 4 / 200, delta=0.2)


class DeepResearchTests(unittest.TestCase):
    def test_parse_queries(self):
        self.assertEqual(parse_queries('["a", "b", "c", "d"]', "x"), ["a", "b", "c"])
        self.assertEqual(parse_queries("not json", "주제"), ["주제"])


if __name__ == "__main__":
    unittest.main()


class GraphBackstopTests(unittest.TestCase):
    def test_notification_requests(self):
        from app.graph import _asks_for_notification as asks

        for q in ("[a]: !내일 비 오면 아침 7시에 알려줘", "[a]: !삼성전자 30만원 넘으면 알려줘",
                  "[a]: !30분 뒤에 알려줘", "[a]: !매일 8시에 날씨 알려줘"):
            self.assertTrue(asks(q), q)
        for q in ("[a]: !삼성전자 주가 알려줘", "[a]: !어떻게 하면 돼? 알려줘", "[a]: !맛집 알려줘"):
            self.assertFalse(asks(q), q)

    def test_backstops_do_not_repeat_after_a_tool_answered(self):
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

        from app.graph import _already_forced

        first = {"messages": [HumanMessage(content="q")]}
        self.assertFalse(_already_forced(first))
        after_tool = {"messages": [HumanMessage(content="q"), AIMessage(content="", tool_calls=[
            {"name": "create_price_alert", "args": {}, "id": "1"}]), ToolMessage(content="ok", tool_call_id="1")]}
        self.assertTrue(_already_forced(after_tool))
        next_turn = {"messages": after_tool["messages"] + [AIMessage(content="done"), HumanMessage(content="q2")]}
        self.assertFalse(_already_forced(next_turn))


class MapleKeyTests(TempDbCase):
    def setUp(self):
        super().setUp()
        from cryptography.fernet import Fernet

        self._patches = [
            patch.object(settings, "maple_key_secret", Fernet.generate_key().decode()),
            patch.object(settings, "public_base_url", "https://bot.example.com"),
            patch.object(settings, "maple_key_allow_http", False),
            patch.object(settings, "admin_senders", set()),
            patch.object(settings, "admin_room_id", 0),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        super().tearDown()

    def command(self, args=(), sender="철수", sender_id=7):
        import asyncio

        return asyncio.run(mw.handle_maple_command(4, sender, "!내보스", list(args), sender_id))

    def token(self, answer):
        import re

        return re.search(r"/maple/key/(\S+)", answer).group(1)

    def test_link_register_lookup_delete(self):
        import asyncio

        from app.services import maple_keys as mk

        answer = self.command()
        self.assertIn("https://bot.example.com/maple/key/", answer)
        token = self.token(answer)
        chars = [{"character_name": "온반", "character_level": 295, "ocid": "x"}]
        with patch.object(mk, "check_key", AsyncMock(side_effect=[None, chars])):
            self.assertFalse(asyncio.run(mk.register(token, "bad-key"))[0])
            done, msg = asyncio.run(mk.register(token, "good-key"))
        self.assertTrue(done)
        self.assertIn("캐릭터 1개", msg)
        self.assertIsNone(mk.load_link(token))  # one use only
        with get_conn() as conn:
            stored = conn.execute("SELECT key_enc FROM maple_api_key").fetchone()["key_enc"]
        self.assertNotIn("good-key", stored)
        self.assertEqual(mk.get_key("id:7"), "good-key")
        with patch.object(mw, "my_boss_status", AsyncMock(return_value="현황")) as status:
            self.assertEqual(self.command(), "현황")
            status.assert_awaited_with(api_key="good-key")
        self.assertIn("지웠어요", self.command(["키삭제"]))
        self.assertIsNone(mk.get_key("id:7"))

    def test_retention_purge_and_last_used(self):
        from datetime import timedelta

        from app.services import maple_keys as mk

        token = self.token(self.command(sender_id=9))  # a user without a key gets a link
        mk.save_key("id:7", "철수", "k7", 1)
        mk.save_key("id:8", "영희", "k8", 1)
        later = mk.now_kst() + timedelta(days=mk.KEY_RETENTION_DAYS - 1)
        with patch.object(mk, "now_kst", return_value=later):
            self.assertEqual(mk.get_key("id:7"), "k7")  # used: keeps it alive
        far = later + timedelta(days=2)
        self.assertEqual(mk.purge_stale(far), (1, 1))
        self.assertEqual(mk.get_key("id:7"), "k7")
        self.assertIsNone(mk.get_key("id:8"))
        self.assertIsNone(mk.load_link(token))

    def test_http_base_url_blocks_links(self):
        with patch.object(settings, "public_base_url", "http://1.2.3.4:8000"):
            self.assertIn("https", self.command())

    def test_attempt_limit_and_new_link_retires_old(self):
        import asyncio

        from app.services import maple_keys as mk

        first = self.token(self.command())
        second = self.token(self.command())
        self.assertIsNone(mk.load_link(first))
        with patch.object(mk, "check_key", AsyncMock(return_value=None)):
            for _ in range(mk.MAX_ATTEMPTS):
                asyncio.run(mk.register(second, "bad"))
        self.assertIsNone(mk.load_link(second))

    def test_page_escapes_names(self):
        from app.services import maple_keys as mk

        page = mk.render_form({"display_name": "<script>x</script>"})
        self.assertNotIn("<script>x", page)
        self.assertIn("&lt;script&gt;", page)


class ToolConfigInjectionTests(unittest.TestCase):
    def test_room_config_is_never_an_llm_argument(self):
        # Older langchain-core exposes `config: RunnableConfig = None` to the model instead of
        # injecting it, so the room would silently fall back to PLAYGROUND_ROOM_ID.
        from app.tools import tools

        for t in tools:
            self.assertNotIn("config", t.args, t.name)


class PublicPathGuardTests(unittest.TestCase):
    def test_tunnel_traffic_only_reaches_public_pages(self):
        from fastapi.testclient import TestClient

        from app import create_app

        client = TestClient(create_app())
        cf = {"cf-ray": "abc", "cf-connecting-ip": "1.2.3.4"}
        self.assertEqual(client.get("/healthz", headers=cf).status_code, 404)
        self.assertEqual(client.post("/chat", json={}, headers=cf).status_code, 404)
        self.assertEqual(client.get("/bot/outbox", headers=cf).status_code, 404)
        # Public pages pass the guard (the route itself answers: unknown token -> 404 page from the route).
        page = client.get("/maple/key/unknown-token", headers=cf)
        self.assertIn("만료", page.text)
        # Local calls are untouched.
        self.assertEqual(client.get("/healthz").status_code, 200)

    def test_search_engine_files(self):
        from fastapi.testclient import TestClient

        from app import create_app

        client = TestClient(create_app())
        cf = {"cf-ray": "abc", "cf-connecting-ip": "1.2.3.4"}
        robots = client.get("/robots.txt", headers=cf)
        self.assertEqual(robots.status_code, 200)
        self.assertIn("Sitemap: https://onbanbot.com/sitemap.xml", robots.text)
        self.assertIn("Disallow: /s/", robots.text)
        sitemap = client.get("/sitemap.xml", headers=cf)
        self.assertEqual(sitemap.status_code, 200)
        self.assertIn("<loc>https://onbanbot.com/commands</loc>", sitemap.text)
        self.assertNotIn("/maple/key", sitemap.text)
        self.assertEqual(client.head("/commands", headers=cf).status_code, 200)
        self.assertIn('rel="canonical" href="https://onbanbot.com/commands"',
                      client.get("/commands", headers=cf).text)


class SiteTests(TempDbCase):
    def test_notice_command_and_pages(self):
        from fastapi.testclient import TestClient

        from app import create_app
        from app.services import site

        self.assertEqual(site.parse_notice_command("!공지등록 업데이트 조건 알림 | 주가 알림\n비 알림"),
                         ("업데이트", "조건 알림", "주가 알림\n비 알림"))
        self.assertEqual(site.parse_notice_command("!공지등록 점검 안내")[0], "공지")
        with patch.object(settings, "admin_senders", {"관리자"}), patch.object(settings, "admin_room_id", 0):
            self.assertIn("관리자만", site.handle_site_command(1, "아무개", "!공지등록", "!공지등록 x | y"))
            self.assertIn("올렸어요", site.handle_site_command(1, "관리자", "!공지등록",
                                                              "!공지등록 업데이트 <b>새 기능</b> | 본문"))
        client = TestClient(create_app())
        cf = {"cf-ray": "abc"}
        home = client.get("/", headers=cf)
        self.assertEqual(home.status_code, 200)
        self.assertIn("Data based on NEXON Open API", home.text)
        self.assertIn("not associated with NEXON Korea", home.text)
        self.assertIn("&lt;b&gt;새 기능&lt;/b&gt;", home.text)  # escaped
        self.assertEqual(client.get("/commands", headers=cf).status_code, 200)
        notices = client.get("/notices?category=업데이트", headers=cf)
        self.assertIn("업데이트 (1)", notices.text)
        self.assertEqual(client.get("/chat", headers=cf).status_code, 404)


class BossStatusFormatTests(unittest.TestCase):
    STATE = {"character_name": "온반", "character_level": 295, "weekly_boss_clear_count": 8,
             "weekly_boss_clear_limit_count": 12, "boss_contents": [
                 {"content_name": "스우", "difficulty": "extreme", "cycle": "bossWeekly", "list_order_no": 35,
                  "registration_flag": "true", "complete_flag": "true"},
                 {"content_name": "더스크", "difficulty": "chaos", "cycle": "bossWeekly", "list_order_no": 47,
                  "registration_flag": "true", "complete_flag": "false"},
                 {"content_name": "카링", "difficulty": "normal", "cycle": "bossWeekly", "list_order_no": 62,
                  "registration_flag": "true", "complete_flag": "false"},
                 {"content_name": "카링", "difficulty": "hard", "cycle": "bossWeekly", "list_order_no": 63,
                  "registration_flag": "false", "complete_flag": "true"},
                 {"content_name": "자쿰", "difficulty": "chaos", "cycle": "bossDaily", "list_order_no": 1,
                  "registration_flag": "true", "complete_flag": "false"}]}

    def test_boss_cleared_at_another_difficulty_is_not_left(self):
        row = mw.remaining_bosses(self.STATE)
        self.assertEqual(row["done"], ["스우(익스트림)", "카링(하드)"])
        self.assertEqual(row["left"], ["더스크(카오스)"])

    def test_format(self):
        rows = [mw.remaining_bosses(self.STATE),
                {"name": "부캐", "level": 210, "cleared": 0, "limit": 12, "done": [], "left": []}]
        text = mw.format_boss_status(rows, NOW)  # Tuesday 12/1
        self.assertIn("12/03(목) 0시 초기화", text)
        self.assertIn("▸ 온반 Lv.295 · 8/12회 (4회 남음)", text)
        self.assertIn("잡음: 스우(익스트림), 카링(하드)", text)
        self.assertIn("남음: 더스크(카오스)", text)
        self.assertIn("등록하지 않은 캐릭터 1개", text)
        self.assertNotIn("부캐", text)

    def test_more_left_than_remaining_clears(self):
        row = {"name": "a", "level": 280, "cleared": 10, "limit": 12, "done": [], "left": ["x", "y", "z"]}
        self.assertIn("이 중 2개까지 결정석 판매 가능", mw.format_boss_status([row], NOW))
        row["cleared"] = 12
        text = mw.format_boss_status([row], NOW)
        self.assertIn("이번 주 끝", text)
        self.assertNotIn("남음: x", text)


class RotateSecretTests(unittest.TestCase):
    def test_rotate_rows(self):
        import sqlite3

        from cryptography.fernet import Fernet

        from scripts.rotate_maple_key_secret import rotate_rows

        old, new = Fernet(Fernet.generate_key()), Fernet(Fernet.generate_key())
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE maple_api_key (user_key TEXT PRIMARY KEY, key_enc TEXT)")
        conn.execute("INSERT INTO maple_api_key VALUES ('id:1', ?)", (old.encrypt(b"k1").decode(),))
        self.assertEqual(rotate_rows(conn, old, new, apply=False), (1, 0))
        enc = conn.execute("SELECT key_enc FROM maple_api_key").fetchone()[0]
        self.assertEqual(old.decrypt(enc.encode()), b"k1")  # dry run wrote nothing
        rotate_rows(conn, old, new, apply=True)
        enc = conn.execute("SELECT key_enc FROM maple_api_key").fetchone()[0]
        self.assertEqual(new.decrypt(enc.encode()), b"k1")

    def test_unreadable_row_blocks_rotation(self):
        import sqlite3

        from cryptography.fernet import Fernet

        from scripts.rotate_maple_key_secret import rotate_rows

        old, new = Fernet(Fernet.generate_key()), Fernet(Fernet.generate_key())
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE maple_api_key (user_key TEXT PRIMARY KEY, key_enc TEXT)")
        conn.execute("INSERT INTO maple_api_key VALUES ('id:1', ?)", (new.encrypt(b"k").decode(),))
        self.assertEqual(rotate_rows(conn, old, new, apply=True), (0, 1))
