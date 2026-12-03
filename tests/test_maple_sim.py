import asyncio
import random
import unittest

from app.services import maple_sim as ms


class StarforceTests(unittest.TestCase):
    def test_cost_formula_matches_published_costs(self):
        # 200제 costs listed by community tools that track the live game
        self.assertEqual([ms.sf_base_cost(200, s) for s in (0, 17, 19, 29)],
                         [223_200, 130_688_600, 578_974_200, 389_303_700])

    def test_step_odds_match_nexon_display(self):
        p, d, _ = ms.sf_step(200, 17, ms.SFOptions())
        self.assertAlmostEqual(p, 0.1575)          # 15% x 1.05 (star catch always on)
        self.assertAlmostEqual(d, 0.0674, places=4)  # Nexon shows 6.74%
        self.assertEqual(ms.sf_step(200, 14, ms.SFOptions())[1], 0)  # no destroy below 15

    def test_options(self):
        base = ms.sf_step(200, 16, ms.SFOptions())
        prevent = ms.sf_step(200, 16, ms.SFOptions(prevent=True))
        self.assertEqual(prevent[1], 0)
        self.assertEqual(prevent[2], base[2] + 2 * ms.sf_base_cost(200, 16))
        shining = ms.sf_step(200, 21, ms.SFOptions(shining=True))
        self.assertAlmostEqual(shining[1], ms.sf_step(200, 21, ms.SFOptions())[1] * 0.7)
        self.assertEqual(shining[2], int(ms.sf_base_cost(200, 21) * 0.7))
        self.assertAlmostEqual(ms.sf_step(200, 22, ms.SFOptions(shining=True))[1],
                               ms.sf_step(200, 22, ms.SFOptions())[1])  # only 21★ or below

    def test_expected_matches_simulation(self):
        o = ms.SFOptions()
        mean, tries, *_ = ms.sf_expected(200, 15, 20, o)
        samples = ms.sf_samples(200, 15, 20, o, n=20000, seed=1)
        self.assertAlmostEqual(samples.mean() / mean, 1, delta=0.03)
        self.assertGreater(tries, 5)

    def test_destroy_at_23_goes_back_to_22(self):
        full = ms.SFOptions(recovery="흔적")
        self.assertEqual(ms._recovery_options(200, 23, full)["흔적"][:2], (22, 4))
        self.assertEqual(ms._recovery_options(200, 18, full)["흔적"][:2], (18, 1))
        self.assertEqual(ms._recovery_options(200, 20, full)["12성"], (12, 1, 0.0))

    def test_recovery_meso_table(self):
        o = ms.SFOptions()
        # starforce.site lists 250제 18성 78.21억, 160제 22성 123.74억, 130제 15성 1.19억
        self.assertAlmostEqual(ms.recovery_meso(250, 18, o) / 1e8, 78.21, delta=0.05)
        self.assertAlmostEqual(ms.recovery_meso(160, 22, o) / 1e8, 123.74, delta=0.05)
        self.assertAlmostEqual(ms.recovery_meso(130, 15, o) / 1e8, 1.19, delta=0.01)
        self.assertAlmostEqual(ms.recovery_meso(250, 18, ms.SFOptions(shining=True)) / 1e8,
                               62.57, delta=0.05)

    def test_auto_recovery_is_never_worse(self):
        for price in (0, 5e9, 5e10):
            auto = ms.sf_expected(250, 15, 22, ms.SFOptions(spare_price=price))[0]
            for pv in (True, False):
                for r in ("흔적", "12성"):
                    forced = ms.sf_expected(250, 15, 22,
                                            ms.SFOptions(prevent=pv, recovery=r, spare_price=price))[0]
                    self.assertLessEqual(auto, forced + 1)

    def test_command(self):
        self.assertIn("평균", ms.handle_sim_command("!스타포스", ["250제", "17", "22"]))
        self.assertIn("이번 한 판", ms.handle_sim_command("!스타포스", ["200", "15", "22", "파방", "돌려"]))
        self.assertIn("최대 8성", ms.handle_sim_command("!스타포스", ["100", "0", "15"]))
        self.assertIn("사용법", ms.handle_sim_command("!스타포스", ["250"]))

    def test_meso_format(self):
        self.assertEqual(ms.fmt_meso(45_000_000), "4,500만")
        self.assertEqual(ms.fmt_meso(3_215_000_000), "32.1억")
        self.assertEqual(ms.fmt_meso(2.2e12), "2.2조")


class CubeTests(unittest.TestCase):
    def table(self, kind="윗잠", tier=4, part=11, level=200):
        return ms.cube_table(ms.POTENTIAL_KINDS[kind], tier, part, level)

    def test_combos_sum_to_one(self):
        self.assertAlmostEqual(sum(p for p, _ in ms.combos(self.table())), 1.0, places=6)

    def test_two_crit_damage_lines_on_gloves(self):
        # line1 10%, line2 2%, line3 0.5%: P(at least two) by hand
        a, b, c = 0.10, 0.02, 0.005
        want = a * b + a * c + b * c - 2 * a * b * c
        p, _ = ms.hit_chance(self.table(), [ms.Goal("크뎀", lines=2)])
        self.assertAlmostEqual(p, want, delta=want * 0.02)

    def test_useful_skill_capped_at_one_line(self):
        for _, lines in ms.combos(self.table()):
            self.assertLessEqual(sum(o.startswith("<쓸만한") for o in lines), 1)

    def test_spare_price_adds_expected_spares(self):
        base_mean, _, _, spares = ms.sf_expected(200, 17, 22, ms.SFOptions(recovery="흔적"))
        priced, *_ = ms.sf_expected(200, 17, 22, ms.SFOptions(recovery="흔적", spare_price=3e8))
        self.assertGreater(spares, 0)
        self.assertAlmostEqual(priced, base_mean + spares * 3e8, delta=1)
        out = ms.handle_sim_command("!스타포스", "200 17 22 노작 3억".split())
        self.assertIn("노작 3억", out)
        self.assertIn("노작값 포함", out)

    def test_sf_option_words(self):
        out = ms.handle_sim_command("!스타포스", "250제 17 22 샤타 MVP 골드".split())
        self.assertIn("샤이닝", out)
        self.assertIn("MVP 골드", out)

    def test_parse_meso(self):
        self.assertEqual(ms.parse_meso("3억"), 3e8)
        self.assertEqual(ms.parse_meso("1억5000만"), 1.5e8)
        self.assertEqual(ms.parse_meso("5000만"), 5e7)
        self.assertIsNone(ms.parse_meso("abc"))

    def test_parse_goal(self):
        self.assertEqual(ms.parse_goal("크뎀2줄"), ms.Goal("크뎀", lines=2))
        self.assertEqual(ms.parse_goal("STR30"), ms.Goal("STR%", total=30))
        self.assertEqual(ms.parse_goal("공격력%21"), ms.Goal("공격력%", total=21))
        self.assertEqual(ms.parse_goal("보공"), ms.Goal("보공", lines=1))
        self.assertIsNone(ms.parse_goal("아무거나"))
        # a trailing % means the percent line, not flat attack
        self.assertEqual(ms.parse_goal("공격력36%"), ms.Goal("공격력%", total=36))
        self.assertEqual(ms.parse_goal("마력21%"), ms.Goal("마력%", total=21))
        self.assertEqual(ms.parse_goal("공격력36"), ms.Goal("공격력", total=36))

    def test_command_joins_spaced_goal(self):
        out = ms.handle_sim_command("!큐브", "윗잠 무기 250 공격력 36%".split())
        self.assertIn("공격력 36% 이상", out)

    def test_main_stat_counts_all_stat(self):
        self.assertTrue(ms.meets(("STR +12%", "올스탯 +9%", "STR +9%"), [ms.Goal("STR%", total=30)]))
        self.assertFalse(ms.meets(("STR +12%", "DEX +9%", "STR +9%"), [ms.Goal("STR%", total=30)]))

    def test_tier_up_respects_pity(self):
        kind = ms.POTENTIAL_KINDS["윗잠"]
        tries, _ = ms.tier_up_expected(kind, 3, 200)
        self.assertLess(tries, 1 / kind.tier_up[3])  # pity at 107 shortens the 71.4 average
        rng = random.Random(0)
        self.assertTrue(all(ms._tier_up_sample(0.0, 107, rng) == 107 for _ in range(5)))

    def test_commands(self):
        out = ms.handle_sim_command("!큐브", ["장갑", "200", "크뎀2줄"])
        self.assertIn("1번에 나올 확률", out)
        self.assertIn("4,500만", out)
        self.assertIn("결과:", ms.handle_sim_command("!큐브", ["장갑", "200", "크뎀2줄", "돌려"]))
        self.assertIn("8,800만", ms.handle_sim_command("!큐브", ["에디", "무기", "200", "공격력%21"]))
        self.assertIn("등급업까지", ms.handle_sim_command("!큐브", ["장갑", "200", "유니크→레전드리"]))
        self.assertIn("소울 잠재", ms.handle_sim_command("!큐브", ["소울", "4단계", "보공2줄"]))
        self.assertIn("모르는 옵션", ms.handle_sim_command("!큐브", ["장갑", "XX"]))
        self.assertIsNone(ms.handle_sim_command("!보스", []))


class ToolTests(unittest.TestCase):
    def test_tools(self):
        from app.tools.maple_sim_tools import cube_simulate, starforce_simulate

        out = asyncio.run(starforce_simulate.ainvoke({"item_level": 250, "start_star": 17, "target_star": 22}))
        self.assertIn("250제 17→22성", out)
        out = asyncio.run(cube_simulate.ainvoke({"goals": "보공 30, 방무", "part": "무기", "item_level": 250}))
        self.assertIn("보공 30% 이상", out)
        out = asyncio.run(cube_simulate.ainvoke({"goals": "보공2줄", "potential": "소울", "soul_stage": 4}))
        self.assertIn("증폭 4단계", out)
        self.assertIn("모르는 부위", asyncio.run(cube_simulate.ainvoke({"goals": "크뎀2줄", "part": "꼬리"})))


if __name__ == "__main__":
    unittest.main()
