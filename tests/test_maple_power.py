import unittest

from app.services import maple_power as mp


def _weapon(name, attack):
    return {
        "item_name": name, "item_equipment_slot": "무기",
        "item_total_option": {"attack_power": str(attack)},
    }


def _docs(reported, cls="히어로", current_item=1, extra=None):
    docs = {
        "character/basic": {"character_class": cls, "character_level": 270},
        "character/stat": {"final_stat": [
            {"stat_name": "전투력", "stat_value": str(reported)},
            {"stat_name": "AP 배분 STR", "stat_value": "1000"},
            {"stat_name": "AP 배분 DEX", "stat_value": "4"},
        ]},
        "character/item-equipment": {
            "preset_no": current_item,
            "item_equipment": [_weapon("낡은 검", 100)],
            "item_equipment_preset_1": [_weapon("낡은 검", 100)],
            "item_equipment_preset_2": [_weapon("좋은 검", 200)],
        },
    }
    docs.update(extra or {})
    return docs


# floor((1000*4 + 4)/100 * attack * 100 * 135 * 100 / 1e6)
_POWER_AT_100 = 5405
_POWER_AT_200 = 10810


class ParseEffectTests(unittest.TestCase):
    def _parse(self, text, fixed=False):
        s = mp.Sheet()
        mp.parse_effect(text, s, fixed=fixed)
        return s

    def test_potential_lines(self):
        s = self._parse("STR +12%")
        self.assertEqual(s.pct["STR"], 12)
        s = self._parse("보스 몬스터 데미지 +40%")
        self.assertEqual((s.boss, s.dmg), (40, 0))
        s = self._parse("공격력 +12%")
        self.assertEqual((s.att_pct, s.att), (12, 0))
        s = self._parse("캐릭터 기준 9레벨 당 DEX +2")
        self.assertEqual(s.per9["DEX"], 2)

    def test_ability_lines(self):
        s = self._parse("모든 능력치 40 증가", fixed=True)
        self.assertEqual((s.nop["STR"], s.nop["LUK"]), (40, 40))
        ab = {"ability_info": [{"ability_value": "AP를 직접 투자한 INT의 10% 만큼 LUK 증가"}]}
        s = mp._ability_sheet(ab, None, {"STR": 0, "DEX": 0, "INT": 1205, "LUK": 4})
        self.assertEqual(s.nop["LUK"], 120)

    def test_set_and_union_lines(self):
        s = self._parse("올스탯  +10, 최대 HP  +250, 공격력  +10, 마력  +10, 보스 몬스터 데미지 +10%")
        self.assertEqual((s.flat["LUK"], s.att, s.mag, s.boss), (10, 10, 10, 10))
        s = self._parse("STR, DEX, LUK 50 증가", fixed=True)
        self.assertEqual((s.nop["STR"], s.nop["LUK"], s.nop["INT"], s.flat["STR"]), (50, 50, 0, 0))
        s = self._parse("공격력/마력 10 증가")
        self.assertEqual((s.att, s.mag), (10, 10))
        s = self._parse("크리티컬 데미지 20.00% 증가")
        self.assertEqual(s.cd, 20)

    def test_lines_that_must_not_count(self):
        # "기운 80%" is not LUK, chance-based and timed effects are not permanent stats.
        s = self._parse("보스 몬스터 처치 시 획득하는 솔 에르다의 기운 80% 증가")
        self.assertEqual(s.pct["LUK"], 0)
        s = self._parse("공격 시 20%의 확률로 데미지 20% 증가")
        self.assertEqual(s.dmg, 0)
        s = self._parse("MP 30 소비하여 2400초 동안 공격력, 마력 4% 증가")
        self.assertEqual(s.att_pct, 0)
        s = self._parse("일반 몬스터 공격 시 데미지 40% 증가")
        self.assertEqual(s.dmg, 0)


class SetCountTests(unittest.TestCase):
    TABLE = {
        "items": {"몽환의 벨트": ["칠흑의 보스 세트"]},
        "armor_prefix": {"아케인셰이드": "아케인셰이드 세트", "에테르넬": "에테르넬 세트"},
        "lucky_weapon_keywords": ["제네시스"],
        "weapon_member": {"제네시스": "에테르넬 세트"},
        "sets": {"아케인셰이드 세트": {"2": "공격력 +30", "4": "보스 몬스터 데미지 +30%"}},
    }

    def _item(self, name, slot="장갑"):
        return {"item_name": name, "item_equipment_slot": slot}

    def test_lucky_weapon_adds_a_piece_only_from_three(self):
        three = [self._item(f"아케인셰이드 {p}") for p in ("장갑", "신발", "망토")]
        weapon = self._item("제네시스 보우", "무기")
        self.assertEqual(mp.set_counts(three, self.TABLE), {"아케인셰이드 세트": 3})
        counts = mp.set_counts(three + [weapon], self.TABLE)
        self.assertEqual(counts["아케인셰이드 세트"], 4)
        self.assertEqual(counts["에테르넬 세트"], 1)
        self.assertEqual(mp.set_counts(three[:2] + [weapon], self.TABLE)["아케인셰이드 세트"], 2)

    def test_set_sheet_adds_every_tier_reached(self):
        items = [self._item(f"아케인셰이드 {p}") for p in ("장갑", "신발", "망토")]
        s = mp._set_sheet_from_table(items, self.TABLE)
        self.assertEqual((s.att, s.boss), (30, 0))
        s = mp._set_sheet_from_table(items + [self._item("제네시스 보우", "무기")], self.TABLE)
        self.assertEqual((s.att, s.boss), (30, 30))

    def test_lucky_weapon_counts_for_meister_but_not_boss_sets(self):
        table = dict(self.TABLE, items={"마이스터링": ["마이스터 세트"], "마이스터 숄더": ["마이스터 세트"],
                                        "마이스터 이어링": ["마이스터 세트"], "몽환의 벨트": ["칠흑의 보스 세트"],
                                        "창세의 뱃지": ["칠흑의 보스 세트"], "고통의 근원": ["칠흑의 보스 세트"]},
                     lucky_named_sets=["마이스터 세트"])
        items = [self._item(n, "반지1") for n in ("마이스터링", "마이스터 숄더", "마이스터 이어링",
                                                 "몽환의 벨트", "창세의 뱃지", "고통의 근원")]
        counts = mp.set_counts(items + [self._item("제네시스 보우", "무기")], table)
        self.assertEqual((counts["마이스터 세트"], counts["칠흑의 보스 세트"]), (4, 3))

    def test_named_item_membership(self):
        self.assertEqual(mp.set_counts([self._item("몽환의 벨트", "벨트")], self.TABLE), {"칠흑의 보스 세트": 1})


class BestPresetTests(unittest.TestCase):
    def test_picks_stronger_equipment_preset(self):
        r = mp.best_preset_power(_docs(_POWER_AT_100), set_table={})
        self.assertTrue(r.supported and r.reliable)
        self.assertAlmostEqual(r.calibration, 1.0)
        self.assertEqual(r.current_presets["item"], 1)
        self.assertEqual(r.best_presets["item"], 2)
        self.assertEqual(r.best, _POWER_AT_200)

    def test_calibration_scales_other_presets(self):
        # Nexon reports 5% more than the model: the other preset gets the same 5%.
        r = mp.best_preset_power(_docs(int(_POWER_AT_100 * 1.05)), set_table={})
        self.assertAlmostEqual(r.best / _POWER_AT_200, 1.05, places=3)

    def test_current_preset_already_best(self):
        docs = _docs(_POWER_AT_200, current_item=2)
        docs["character/item-equipment"]["item_equipment"] = [_weapon("좋은 검", 200)]
        r = mp.best_preset_power(docs, set_table={})
        self.assertEqual(r.best_presets, r.current_presets)
        self.assertEqual(r.best, r.reported)

    def test_stat_document_from_another_state_is_flagged(self):
        r = mp.best_preset_power(_docs(_POWER_AT_100 * 3), set_table={})
        self.assertFalse(r.reliable)
        self.assertEqual(r.best_presets["item"], 2)
        self.assertGreaterEqual(r.best, r.reported)

    def test_union_and_ability_presets_are_compared(self):
        extra = {
            "user/union-raider": {
                "use_preset_no": 1,
                "union_state_stat": ["일반 몬스터 공격 시 데미지 40% 증가"],
                "union_state_stat_preset": [
                    {"preset_no": 1, "union_state_stat": ["일반 몬스터 공격 시 데미지 40% 증가"]},
                    {"preset_no": 2, "union_state_stat": ["보스 몬스터 공격 시 데미지 40% 증가"]},
                    {"preset_no": 3, "union_state_stat": []},
                ],
            },
            "character/ability": {
                "preset_no": 1,
                "ability_info": [{"ability_value": "아이템 드롭률 20% 증가"}],
                "ability_preset_1": {"ability_info": [{"ability_value": "아이템 드롭률 20% 증가"}]},
                "ability_preset_2": {"ability_info": [{"ability_value": "보스 몬스터 공격 시 데미지 20% 증가"}]},
            },
        }
        r = mp.best_preset_power(_docs(_POWER_AT_100, extra=extra), set_table={})
        self.assertEqual(r.best_presets, {"item": 2, "hyper": 1, "ability": 2, "union": 2})
        self.assertEqual(r.best, 17297)  # attack 200, boss damage +60%

    def test_unsupported_class(self):
        r = mp.best_preset_power(_docs(1000, cls="초보자"), set_table={})
        self.assertFalse(r.supported)
        self.assertEqual(r.reported, 1000)

    def test_preset_without_title_keeps_worn_title(self):
        docs = _docs(_POWER_AT_100)
        item = docs["character/item-equipment"]
        item["title"] = {"title_name": "T", "title_description": "보스 몬스터 데미지 +30%"}
        item["title_preset2"] = {"title_name": None, "title_description": None}
        self.assertEqual(mp._title_sheet(item, 2, None).boss, 30)


class SkillDetectionTests(unittest.TestCase):
    def _sheet(self, *skills):
        doc = {"character_skill": [
            {"skill_name": n, "skill_level": 1, "skill_effect": e} for n, e in skills
        ]}
        return mp._skill_sheet(doc)

    def test_unknown_event_buff_counts_without_a_list(self):
        s = self._sheet(("처음 보는 이벤트 버프", "보스 몬스터 공격 시 데미지 20% 증가\n공격력/마력 20 증가"))
        self.assertEqual((s.boss, s.att, s.mag), (20, 20, 20))

    def test_active_and_class_skills_do_not_count(self):
        s = self._sheet(
            ("영웅의 메아리", "MP 30 소비하여 2400초 동안 공격력, 마력 4% 증가\n재사용 대기시간 300초"),
            ("엘리멘탈 엑스퍼트", "공격력과 마력 10% 증가"),
            ("연합의 의지", "영구적으로 힘 5, 민첩 5, 지능 5, 행운 5, 공격력 5, 마력 5 증가"),
        )
        self.assertEqual((s.att, s.att_pct, s.flat["STR"]), (0, 0, 0))

    def test_passive_part_of_active_skill_counts(self):
        s = self._sheet(("루나 게더링", "스킬 사용 시 맵에 드롭되어 있는 모든 아이템을 획득\n재사용 대기시간 90초\n"
                                     "[패시브 효과 : 공격력 15, 마력 15 증가]"))
        self.assertEqual(s.att, 15)

    def test_only_higher_blessing_applies(self):
        s = self._sheet(("정령의 축복", "공격력 20, 마력 20 증가"), ("여제의 축복", "공격력 30, 마력 30 증가"))
        self.assertEqual(s.att, 30)


class SpecialClassTests(unittest.TestCase):
    def test_xenon_uses_three_stats(self):
        s = mp.Sheet()
        for st in ("STR", "DEX", "LUK"):
            s.flat[st] = 1000
        self.assertAlmostEqual(mp._stat_term(s, "제논", 270), 3000 * 3.5 / 100)

    def test_demon_avenger_main_stat_from_hp(self):
        s = mp.Sheet(hp_pure=14000, hp_half=0, hp_rest=17500, hp_pct=0, hp_fixed=17500)
        # 14000/14 + (14000+17500+17500-14000)/17.5 = 1000 + 2000
        self.assertAlmostEqual(mp._demon_avenger_main(s), 3000)

    def test_class_correction_ranges(self):
        self.assertEqual(mp._class_correction("제논", 2e8), 0.75)
        self.assertEqual(mp._class_correction("제논", 1e6), 0.85)
        self.assertEqual(mp._class_correction("데몬어벤져", 1e9), 0.85)
        self.assertEqual(mp._class_correction("데몬어벤져", 1e6), 0.75)
        self.assertEqual(mp._class_correction("히어로", 1e8), 1.0)

    def test_conversion_star_force(self):
        items = [{"item_equipment_slot": "모자", "starforce": "22"}] * 6 + [
            {"item_equipment_slot": "훈장", "starforce": "22"}]
        xenon = mp._conversion_sheet(items, "제논")
        self.assertEqual(xenon.flat["LUK"], 70)  # 132 stars, capped at 100
        da = mp._conversion_sheet(items, "데몬어벤져")
        self.assertEqual(da.hp_rest, 132 * 135)

    def test_xenon_counts_thief_and_pirate_armor_separately(self):
        table = {
            "armor_prefix": {"에테르넬": "에테르넬 세트"},
            "armor_group_tokens": {"시프": "도적", "파이렛": "해적"},
            "weapon_member": {"데스티니": "에테르넬 세트"},
            "lucky_weapon_keywords": ["데스티니"],
        }
        items = [{"item_name": f"에테르넬 파이렛{p}", "item_equipment_slot": p} for p in ("숄더", "헬름", "팬츠")]
        items += [{"item_name": "에테르넬 시프아머", "item_equipment_slot": "상의"},
                  {"item_name": "데스티니 에너지소드", "item_equipment_slot": "무기"}]
        self.assertEqual(mp.set_counts(items, table), {"에테르넬 세트(해적)": 4, "에테르넬 세트(도적)": 2})


class WeaponNormalisationTests(unittest.TestCase):
    def _weapon(self, name, part, base, star, add, scroll=72, stars=22, key="attack_power"):
        return {
            "item_name": name, "item_equipment_slot": "무기", "item_equipment_part": part, "starforce": str(stars),
            "item_base_option": {key: str(base)}, "item_starforce_option": {key: str(star)},
            "item_add_option": {key: str(add)}, "item_etc_option": {key: str(scroll)},
        }

    def test_star_force_rule_matches_real_weapons(self):
        # Destiny weapons at 22 stars with 8 scrolls (72): star force 277 (bow), 252 (gun), 310 (staff);
        # stars 16..22 add the same 123 to each.
        self.assertEqual(mp._star_force_low(349 + 72, 22) + 123, 277)
        self.assertEqual(mp._star_force_low(273 + 72, 22) + 123, 252)
        self.assertEqual(mp._star_force_low(445 + 72, 22) + 123, 310)

    def test_bow_is_unchanged(self):
        bow = self._weapon("데스티니 보우", "활", 349, 277, 251)
        self.assertEqual(mp._weapon_normalisation(bow, "윈드브레이커").att, 0)

    def test_weapon_becomes_the_real_bow(self):
        # Real Destiny gun 273+252+196 vs real Destiny bow 349+277+251 (same scrolls, stars, flame stage).
        gun = self._weapon("데스티니 리볼버", "건", 273, 252, 196)
        self.assertEqual(mp._weapon_normalisation(gun, "캡틴").att, (349 + 277 + 251) - (273 + 252 + 196))
        staff = self._weapon("데스티니 스태프", "스태프", 445, 310, 320, key="magic_power")
        s = mp._weapon_normalisation(staff, "비숍")
        self.assertEqual((s.mag, s.att), ((349 + 277 + 251) - (445 + 310 + 320), 0))

    def test_unknown_tier_and_zero_are_skipped(self):
        self.assertEqual(mp._weapon_normalisation(self._weapon("파프니르 보우", "활", 160, 0, 0), "신궁").att, 0)
        self.assertEqual(mp._weapon_normalisation(self._weapon("데스티니 블레이드", "태도", 370, 0, 0), "제로").att, 0)


class FormatTests(unittest.TestCase):
    def test_format_power(self):
        self.assertEqual(mp.format_power(673522726), "6억 7352만")
        self.assertEqual(mp.format_power(300000000), "3억")
        self.assertEqual(mp.format_power(54054), "5만")

    def test_describe_presets(self):
        self.assertEqual(
            mp.describe_presets({"item": 2, "hyper": 1, "ability": None, "union": 3}),
            "장비 2번, 하이퍼스탯 1번, 유니온 3번",
        )

    def test_bundled_set_table_loads(self):
        table = mp.load_set_table()
        self.assertIn("칠흑의 보스 세트", table["sets"])
        self.assertIn("몽환의 벨트", table["items"])


if __name__ == "__main__":
    unittest.main()
