"""MapleStory combat power per preset, computed from Nexon Open API documents.

`character/stat` only reports combat power for the presets that were active at
query time. This module rebuilds the stat sheet from the raw documents for every
preset combination (equipment x hyper stat x ability x union), evaluates the
combat power formula for each, and reports the best one.

The sheet does not model everything the game counts exactly (weapon normalisation
is approximated, a few per-character details are missing), so the result is calibrated: the same model is evaluated for the
presets that were active, compared with Nexon's reported value, and the ratio is
applied to the other combinations. `calibration` in the result is that ratio;
1.0 means the model reproduced Nexon's number exactly.

Pure functions only: no network, no settings. Fetching lives in the tool.
"""

from __future__ import annotations

import itertools
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

STATS = ("STR", "DEX", "INT", "LUK")

# (main stats, sub stats). Classes missing here are not supported.
_JOB_STATS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
for _names, _main, _sub in (
    ("히어로 팔라딘 다크나이트 바이퍼 캐논마스터 소울마스터 스트라이커 미하일 블래스터 데몬슬레이어 아란 은월 카이저 아델 아크 렌 제로",
     ("STR",), ("DEX",)),
    ("아크메이지(불,독) 아크메이지(썬,콜) 비숍 플레임위자드 배틀메이지 에반 루미너스 일리움 라라 레테 키네시스",
     ("INT",), ("LUK",)),
    ("보우마스터 신궁 패스파인더 캡틴 윈드브레이커 와일드헌터 메카닉 메르세데스 엔젤릭버스터 카인",
     ("DEX",), ("STR",)),
    ("나이트로드 나이트워커 팬텀 칼리 호영", ("LUK",), ("DEX",)),
    ("섀도어 듀얼블레이더 카데나", ("LUK",), ("DEX", "STR")),
):
    for _n in _names.split():
        _JOB_STATS[_n] = (_main, _sub)
# Classes whose stat term is not (main x 4 + sub); see _stat_term().
_JOB_STATS["제논"] = (("STR", "DEX", "LUK"), ())
_JOB_STATS["데몬어벤져"] = (("HP",), ("STR",))
XENON, DEMON_AVENGER = "제논", "데몬어벤져"

_MAGIC_CLASSES = set(
    "아크메이지(불,독) 아크메이지(썬,콜) 비숍 플레임위자드 배틀메이지 에반 루미너스 일리움 라라 레테 키네시스".split()
)

# Ammunition is not in the API; assume the best one of each kind is equipped.
_CONSUMABLE_ATTACK = {
    "보우마스터": 9, "신궁": 9, "윈드브레이커": 9, "와일드헌터": 9,
    "나이트로드": 29, "나이트워커": 29, "캡틴": 22,
}

# Grade-0 skills. Event buffs (윈터 파워업, 루나 파워업, 초월 ...) count toward combat
# power and change every patch, so they are not listed: any grade-0 skill whose
# effect text is a permanent stat bonus counts, except the class skills below.
# Class skills only change when a class is added. They were collected by fetching
# grade-0 skills of every class (2026-12-01): event buffs showed up in 44-49 of the
# 49 classes, these in one class family only.
_CLASS_SKILLS = {
    # Nexon does not count these (all skills except event/pet buffs are excluded).
    "연합의 의지",  # shared by every class but known not to count
    "엘리멘탈 엑스퍼트", "엘리멘탈 하모니", "패이스", "계승된 의지", "디바인 포스", "래피드 타임",
    "리졸브 타임", "륀느의 가호", "하이 덱스터러티", "멀티래터럴 I", "되찾은 기억", "괴이봉인",
    "히든 피스", "파워 오브 라이트", "여제의 외침", "리셔플스위치: 공격모드", "리셔플스위치: 방어모드",
    "왕의 자격", "서플러스 서플라이", "트랜스피규레이션", "데모닉 블러드", "정령 결속 1식",
    "컴뱃 스탭", "매직 서킷", "블러드 컨트랙트", "아스트라 인퓨전", "컨버전 스타포스",
}
_BLESSING_SKILLS = {"정령의 축복", "여제의 축복"}
# Active skills (consume MP, last N seconds...) only count through their
# "[패시브 효과 : ...]" part, e.g. 루나 게더링.
_ACTIVE_RE = re.compile(r"소비|동안|재사용 대기시간|확률|사용 시")
_PASSIVE_BRACKET_RE = re.compile(r"\[패시브 효과\s*:\s*([^\]]+)\]")

# Cumulative multiplier of a HEXA stat main option at level 1..10.
_HEXA_MAIN_STEPS = (0, 1, 2, 3, 4, 6, 8, 10, 13, 16, 20)
# name -> (sheet key, value per step); "주력 스탯" is resolved per class.
_HEXA_UNIT = {
    "공격력 증가": ("att", 5.0), "마력 증가": ("mag", 5.0),
    "크리티컬 데미지 증가": ("cd", 0.35), "보스 데미지 증가": ("boss", 1.0),
    "데미지 증가": ("dmg", 0.75), "주력 스탯 증가": ("main", 100.0),
}

# Usual range of reported / modelled, and its median, from ranking samples
# (2026-12-01: 175 characters of other classes, 43 Xenon, 42 Demon Avenger; the
# range covers about p5..p97). Xenon and Demon Avenger sit lower because their
# formulas are only approximated.
_CALIBRATION_DEFAULT = (0.94, 1.12, 1.035)
_CALIBRATION_BY_CLASS = {"제논": (0.81, 0.97, 0.894), "데몬어벤져": (0.76, 0.95, 0.837)}
# Xenon HEXA "주력 스탯 증가": each of STR/DEX/LUK gets half the usual value. Fitted on
# 40 Xenon (14 with the core): at 0.5 their calibration matches those without it.
_XENON_HEXA_SHARE = 0.5

# Conversion Star Force: equipment star force (medal excluded) turns into stats.
# Xenon: STR/DEX/LUK +7 per 10 stars, up to 100 stars (skill description).
_XENON_CONVERSION_STEP, _XENON_CONVERSION_MAX = 7, 100
# Demon Avenger: max HP per star, by the total star count (나무위키 '데몬 어벤져/스킬').
# The whole total uses the rate of the bracket it falls in.
_DA_CONVERSION_MAX = 435
_DA_CONVERSION_HP = (
    (10, 35), (35, 60), (60, 80), (90, 100), (125, 120), (150, 135), (175, 138), (200, 140),
    (225, 142), (250, 144), (270, 146), (290, 148), (310, 150), (320, 152), (330, 154),
    (340, 156), (350, 158), (360, 160), (370, 162), (380, 164), (390, 166), (435, 168),
)
# Demon Avenger main stat (블러드 컨트랙트): pure HP 14 per point, other HP 17.5 per
# point, equipment HP counts half. Pure HP = 344 + 15 x level + HP from AP.
_DA_BASE_HP, _DA_HP_PER_LEVEL, _DA_PURE_DIVISOR, _DA_EXTRA_DIVISOR = 344, 15, 14.0, 17.5
_DA_HEXA_HP_PER_POINT = 21  # HEXA "주력 스탯 증가" becomes HP at the symbol rate
_DA_WILLPOWER_HP_PER_5 = 100  # 의지 성향: max HP +100 per 5 levels

# Documents best_preset_power() reads, as paths under the Nexon API base URL.
REQUIRED_DOCS = (
    "character/basic", "character/stat", "character/item-equipment", "character/set-effect",
    "character/hyper-stat", "character/ability", "character/symbol-equipment",
    "character/hexamatrix-stat", "character/other-stat", "character/pet-equipment",
    "character/cashitem-equipment", "character/skill", "user/union-raider",
    "user/union-artifact", "user/union-champion", "character/propensity",
)

_PRESET_LABELS = {"item": "장비", "hyper": "하이퍼스탯", "ability": "어빌리티", "union": "유니온"}


def describe_presets(presets: dict) -> str:
    return ", ".join(f"{_PRESET_LABELS[k]} {v}번" for k, v in presets.items() if v)


def format_power(value: int) -> str:
    """673522726 -> '6억 7352만'."""
    eok, man = divmod(int(value) // 10_000, 10_000)
    if eok and man:
        return f"{eok}억 {man}만"
    if eok:
        return f"{eok}억"
    return f"{man}만"


# Nexon evaluates the weapon as if it were a bow of the same tier. Bow base attack
# per tier, read from bows in the sampled characters (Arcane/Absolab from game data).
_BOW_BASE_ATTACK = {"데스티니": 349, "제네시스": 318, "아케인셰이드": 276, "앱솔랩스": 192}
_NO_WEAPON_NORMALISATION = {"제로"}

_SET_TABLE_PATH = Path(__file__).resolve().parent.parent / "assets" / "maple_sets.json"


@dataclass
class Sheet:
    flat: dict = field(default_factory=lambda: dict.fromkeys(STATS, 0.0))
    pct: dict = field(default_factory=lambda: dict.fromkeys(STATS, 0.0))
    nop: dict = field(default_factory=lambda: dict.fromkeys(STATS, 0.0))  # not scaled by stat %
    per9: dict = field(default_factory=lambda: dict.fromkeys(STATS, 0.0))  # per 9 character levels
    att: float = 0.0
    mag: float = 0.0
    att_pct: float = 0.0
    mag_pct: float = 0.0
    dmg: float = 0.0
    boss: float = 0.0
    cd: float = 0.0
    fd: float = 0.0
    # Max HP, only used by Demon Avenger. hp_half is equipment HP already halved.
    hp_pure: float = 0.0
    hp_half: float = 0.0
    hp_rest: float = 0.0   # other flat HP, scaled by HP %
    hp_pct: float = 0.0
    hp_fixed: float = 0.0  # flat HP not scaled by HP % (symbols, union, ability)

    def add(self, other: "Sheet") -> "Sheet":
        for name in _DICT_FIELDS:
            mine, theirs = getattr(self, name), getattr(other, name)
            for s in STATS:
                mine[s] += theirs[s]
        for name in _NUM_FIELDS:
            setattr(self, name, getattr(self, name) + getattr(other, name))
        return self


_DICT_FIELDS = ("flat", "pct", "nop", "per9")
_NUM_FIELDS = (
    "att", "mag", "att_pct", "mag_pct", "dmg", "boss", "cd", "fd",
    "hp_pure", "hp_half", "hp_rest", "hp_pct", "hp_fixed",
)


# ---------------------------------------------------------------- text parsing

_STAT_ALIASES = {
    "STR": ("STR",), "힘": ("STR",), "DEX": ("DEX",), "민첩성": ("DEX",), "민첩": ("DEX",),
    "INT": ("INT",), "지능": ("INT",), "지력": ("INT",), "LUK": ("LUK",), "행운": ("LUK",), "운": ("LUK",),
    "올스탯": STATS, "ALLSTAT": STATS, "모든 스탯": STATS, "모든 능력치": STATS,
}
_NAME = (
    r"보스 몬스터 공격 시 데미지|보스 몬스터 데미지|보스 데미지|크리티컬 데미지|최종 데미지|"
    r"일반 몬스터 공격 시 데미지|일반 몬스터 데미지|상태 이상에 걸린 대상 공격 시 데미지|데미지|"
    r"모든 능력치|모든 스탯|올스탯|ALLSTAT|STR|DEX|INT|LUK|힘|민첩성|민첩|지능|지력|행운|운|"
    r"공격력|마력|최대 HP|최대 MP|HP|MP"
)
# The lookbehind keeps short names from matching inside other words ("기운" is not "운").
_CLAUSE_RE = re.compile(
    rf"(?<![가-힣A-Za-z])((?:{_NAME})(?:\s*(?:,|/|과|와|및)\s*(?:{_NAME}))*)"
    rf"\s*:?\s*\+?\s*(\d+(?:\.\d+)?)\s*(%?)"
)
_NAME_RE = re.compile(_NAME)
_PER_LEVEL_RE = re.compile(r"캐릭터 기준 (\d+)레벨 당 (STR|DEX|INT|LUK)\s*:?\s*\+?(\d+)")


def parse_effect(text: str | None, sheet: Sheet, fixed: bool = False, hp: str = "rest") -> None:
    """Add the stats written in one effect line to `sheet`.

    fixed=True puts flat STR/DEX/INT/LUK into the bucket that stat % does not scale
    (symbols, hyper stat, union...). `hp` picks the bucket for flat max HP: "half"
    (equipment, halved per line), "rest" or "fixed". Lines describing chance-based
    effects are skipped.
    """
    if not text:
        return
    for line in re.split(r"[\r\n]+", text):
        if "확률로" in line or "초 동안" in line or "초간" in line:
            continue
        for m in _PER_LEVEL_RE.finditer(line):
            if int(m.group(1)) == 9:
                sheet.per9[m.group(2)] += float(m.group(3))
        line = _PER_LEVEL_RE.sub("", line)
        for m in _CLAUSE_RE.finditer(line):
            value, is_pct = float(m.group(2)), m.group(3) == "%"
            for name in _NAME_RE.findall(m.group(1)):
                _apply(sheet, name, value, is_pct, fixed, hp)


def _apply(sheet: Sheet, name: str, value: float, is_pct: bool, fixed: bool, hp: str) -> None:
    if name in ("최대 HP", "HP"):
        if is_pct:
            sheet.hp_pct += value
        elif hp == "half":
            sheet.hp_half += value // 2
        elif hp == "fixed":
            sheet.hp_fixed += value
        else:
            sheet.hp_rest += value
    elif name in _STAT_ALIASES:
        bucket = sheet.pct if is_pct else (sheet.nop if fixed else sheet.flat)
        for s in _STAT_ALIASES[name]:
            bucket[s] += value
    elif name == "공격력":
        if is_pct:
            sheet.att_pct += value
        else:
            sheet.att += value
    elif name == "마력":
        if is_pct:
            sheet.mag_pct += value
        else:
            sheet.mag += value
    elif name in ("보스 몬스터 공격 시 데미지", "보스 몬스터 데미지", "보스 데미지"):
        sheet.boss += value
    elif name == "데미지":
        sheet.dmg += value
    elif name == "크리티컬 데미지":
        sheet.cd += value
    elif name == "최종 데미지":
        sheet.fd += value


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


# ------------------------------------------------------------------- sources

def _item_sheet(item: dict) -> Sheet:
    s = Sheet()
    total = item.get("item_total_option") or {}
    for stat in STATS:
        s.flat[stat] += _num(total.get(stat.lower()))
        s.pct[stat] += _num(total.get("all_stat"))
    s.att += _num(total.get("attack_power")) + _num(item.get("soul_pad"))
    s.mag += _num(total.get("magic_power")) + _num(item.get("soul_mad"))
    s.boss += _num(total.get("boss_damage"))
    s.dmg += _num(total.get("damage"))
    s.hp_half += _num(total.get("max_hp")) // 2
    s.hp_pct += _num(total.get("max_hp_rate"))
    exceptional = item.get("item_exceptional_option") or {}  # not included in the total
    for stat in STATS:
        s.flat[stat] += _num(exceptional.get(stat.lower()))
    s.att += _num(exceptional.get("attack_power"))
    s.mag += _num(exceptional.get("magic_power"))
    s.hp_half += _num(exceptional.get("max_hp")) // 2
    for key in ("potential_option_1", "potential_option_2", "potential_option_3",
                "additional_potential_option_1", "additional_potential_option_2",
                "additional_potential_option_3", "soul_option",
                "soul_potential_option_1", "soul_potential_option_2", "soul_potential_option_3"):
        parse_effect(item.get(key), s, hp="half")
    return s


def equipment_items(item_doc: dict, preset: int | None) -> list[dict]:
    """Items of one equipment preset (None = the list that is currently worn)."""
    items = item_doc.get(f"item_equipment_preset_{preset}") if preset else None
    if not items:
        items = item_doc.get("item_equipment") or []
    extra = (item_doc.get("dragon_equipment") or []) + (item_doc.get("mechanic_equipment") or [])
    return list(items) + extra


def _star_force_low(attack: float, stars: int) -> int:
    """Weapon attack from stars 1..15: each star adds (current attack // 50) + 1.
    Stars 16+ add a fixed amount by item level, the same for every weapon type."""
    total = 0
    for _ in range(min(stars, 15)):
        total += int(attack + total) // 50 + 1
    return total


def _weapon_normalisation(item: dict, cls: str) -> Sheet:
    """Difference between the bow-equivalent weapon attack and the real one.

    The bow of the same tier gets the same scroll attack, the same star count and the
    same additional-option stage. Star force is recomputed for stars 1..15 (stars 16+
    are equal for both); the additional option is scaled by bow base / weapon base."""
    s = Sheet()
    if item.get("item_equipment_slot") != "무기" or cls in _NO_WEAPON_NORMALISATION:
        return s
    bow = next((v for k, v in _BOW_BASE_ATTACK.items() if (item.get("item_name") or "").startswith(k)), None)
    if not bow:
        return s
    key = "magic_power" if cls in _MAGIC_CLASSES else "attack_power"
    base = _num((item.get("item_base_option") or {}).get(key))
    if base <= 0:
        return s
    star = _num((item.get("item_starforce_option") or {}).get(key))
    add = _num((item.get("item_add_option") or {}).get(key))
    scroll = _num((item.get("item_etc_option") or {}).get(key))
    stars = int(_num(item.get("starforce")))
    if item.get("starforce_scroll_flag") == "사용":
        # Star force scroll rules differ; scale base and star force by the ratio instead.
        delta = math.floor((base + star) * bow / base) - (base + star)
    else:
        delta = (bow - base) + _star_force_low(bow + scroll, stars) - _star_force_low(base + scroll, stars)
    delta += round(add * bow / base) - add
    if cls in _MAGIC_CLASSES:
        s.mag += delta
    else:
        s.att += delta
    return s


def _items_sheet(items: list[dict], cls: str = "") -> Sheet:
    s = Sheet()
    has_special_ring = any(
        (i.get("item_equipment_slot") or "").startswith("반지") and int(_num(i.get("special_ring_level"))) > 0
        for i in items
    )
    for item in items:
        # The spare special-ring slot only applies while a special ring is worn.
        if item.get("item_equipment_slot") == "예비 특수 반지" and not has_special_ring:
            continue
        s.add(_item_sheet(item))
        s.add(_weapon_normalisation(item, cls))
    s.add(_conversion_sheet(items, cls))
    return s


def _conversion_sheet(items: list[dict], cls: str) -> Sheet:
    """Conversion Star Force of Xenon / Demon Avenger (depends on the equipment preset)."""
    s = Sheet()
    if cls not in (XENON, DEMON_AVENGER):
        return s
    stars = sum(int(_num(i.get("starforce"))) for i in items if i.get("item_equipment_slot") != "훈장")
    if cls == XENON:
        bonus = min(stars, _XENON_CONVERSION_MAX) // 10 * _XENON_CONVERSION_STEP
        for st in ("STR", "DEX", "LUK"):
            s.flat[st] += bonus
    else:
        stars = min(stars, _DA_CONVERSION_MAX)
        rate = next((hp for upto, hp in _DA_CONVERSION_HP if stars <= upto), 0)
        s.hp_rest += stars * rate
    return s


def _title_sheet(item_doc: dict, preset: int | None, now: datetime | None) -> Sheet:
    """Title of one equipment preset (None = the title that is currently worn)."""
    s = Sheet()
    title = (item_doc.get(f"title_preset{preset}") if preset else None) or {}
    if not title.get("title_name"):  # a preset without its own title keeps the worn one
        title = item_doc.get("title") or {}
    expire = title.get("date_option_expire")
    if expire and now and expire != "expired":
        try:
            if datetime.fromisoformat(expire).replace(tzinfo=None) < now.replace(tzinfo=None):
                return s
        except ValueError:
            pass
    if expire == "expired":
        return s
    parse_effect(title.get("title_description"), s)
    return s


def _option_list_sheet(options: list | None) -> Sheet:
    s = Sheet()
    for opt in options or []:
        parse_effect(f"{opt.get('option_type')} +{opt.get('option_value')}", s, hp="half")
    return s


def _cash_pet_sheet(docs: dict) -> Sheet:
    s = Sheet()
    cash = docs.get("character/cashitem-equipment") or {}
    preset = cash.get("preset_no")
    items = cash.get(f"cash_item_equipment_preset_{preset}") or cash.get("cash_item_equipment_base") or []
    seen = set()
    for item in list(items) + list(cash.get("additional_cash_item_equipment_base") or []):
        key = (item.get("cash_item_equipment_slot"), item.get("cash_item_name"))
        if key in seen:
            continue
        seen.add(key)
        s.add(_option_list_sheet(item.get("cash_item_option")))
    pet = docs.get("character/pet-equipment") or {}
    for i in (1, 2, 3):
        s.add(_option_list_sheet((pet.get(f"pet_{i}_equipment") or {}).get("item_option")))
    return s


def _hyper_sheet(hyper_doc: dict, preset: int) -> Sheet:
    s = Sheet()
    for row in hyper_doc.get(f"hyper_stat_preset_{preset}") or []:
        parse_effect(row.get("stat_increase"), s, fixed=True)
    return s


_AP_SHARE_RE = re.compile(r"AP를 직접 투자한 (STR|DEX|INT|LUK)의 (\d+)% 만큼 (STR|DEX|INT|LUK) 증가")


def _ability_sheet(ability_doc: dict, preset: int | None, ap: dict | None = None) -> Sheet:
    """`ap` is the AP put into each stat; some ability lines give a share of it."""
    s = Sheet()
    block = ability_doc.get(f"ability_preset_{preset}") if preset else None
    rows = (block or {}).get("ability_info") or ability_doc.get("ability_info") or []
    for row in rows:
        text = row.get("ability_value") or ""
        m = _AP_SHARE_RE.search(text)
        if m:
            source, share, target = m.group(1), int(m.group(2)), m.group(3)
            s.nop[target] += (ap or {}).get(source, 0) * share // 100
            continue
        parse_effect(text, s, fixed=True, hp="fixed")
    return s


def _ap_stats(docs: dict) -> dict:
    stat = {r["stat_name"]: r["stat_value"] for r in (docs.get("character/stat") or {}).get("final_stat") or []}
    return {st: int(_num(stat.get(f"AP 배분 {st}"))) for st in STATS}


def union_presets(raider_doc: dict) -> list[int]:
    """Occupied-stat presets that have something set."""
    return [
        int(_num(p.get("preset_no"))) for p in raider_doc.get("union_state_stat_preset") or []
        if p.get("union_state_stat")
    ]


def _union_sheet(raider_doc: dict, preset: int | None) -> Sheet:
    """Raider effects have no presets; only the occupied (grid) effects do."""
    s = Sheet()
    occupied = raider_doc.get("union_state_stat") or []
    for p in raider_doc.get("union_state_stat_preset") or []:
        if preset and int(_num(p.get("preset_no"))) == preset and p.get("union_state_stat"):
            occupied = p["union_state_stat"]
    for line in (raider_doc.get("union_raider_stat") or []) + list(occupied):
        parse_effect(line, s, fixed=True, hp="fixed")
    return s


def _common_sheet(docs: dict, cls: str, level: int, now: datetime | None) -> Sheet:
    """Everything that does not depend on a preset choice."""
    s = Sheet()
    main = _JOB_STATS[cls][0][0]
    stat = {r["stat_name"]: r["stat_value"] for r in (docs.get("character/stat") or {}).get("final_stat") or []}
    for st in STATS:
        s.flat[st] += _num(stat.get(f"AP 배분 {st}"))
    s.add(_cash_pet_sheet(docs))
    for sym in (docs.get("character/symbol-equipment") or {}).get("symbol") or []:
        s.hp_fixed += _num(sym.get("symbol_hp"))
        if cls == XENON:  # Xenon symbols are split over STR/DEX/LUK
            for st in STATS:
                s.nop[st] += _num(sym.get(f"symbol_{st.lower()}"))
        elif main in STATS:
            # A symbol always feeds the current main stat, whichever column the API puts it in.
            s.nop[main] += sum(_num(sym.get(f"symbol_{st.lower()}")) for st in STATS)
    if cls == DEMON_AVENGER:
        s.hp_pure += _DA_BASE_HP + _DA_HP_PER_LEVEL * level + _num(stat.get("AP 배분 HP"))
        willpower = int(_num((docs.get("character/propensity") or {}).get("willingness_level")))
        s.hp_rest += willpower // 5 * _DA_WILLPOWER_HP_PER_5
    for row in (docs.get("user/union-artifact") or {}).get("union_artifact_effect") or []:
        parse_effect(row.get("name"), s, fixed=True)  # HP here is scaled by HP %
    for champ in (docs.get("user/union-champion") or {}).get("union_champion") or []:
        for badge in champ.get("champion_badge_info") or []:
            parse_effect(badge.get("stat"), s, fixed=True)
    for other in (docs.get("character/other-stat") or {}).get("other_stat") or []:
        for row in other.get("stat_info") or []:
            parse_effect(f"{row.get('stat_name')} +{row.get('stat_value')}", s)
    hexa = docs.get("character/hexamatrix-stat") or {}
    for key in ("character_hexa_stat_core", "character_hexa_stat_core_2", "character_hexa_stat_core_3"):
        for core in hexa.get(key) or []:
            _hexa_core(core, s, cls)
    s.add(_skill_sheet(docs.get("character/skill") or {}))
    s.att += _CONSUMABLE_ATTACK.get(cls, 0)
    return s


def _hexa_core(core: dict, s: Sheet, cls: str) -> None:
    rows = (
        (core.get("main_stat_name"), _HEXA_MAIN_STEPS[min(int(_num(core.get("main_stat_level"))), 10)]),
        (core.get("sub_stat_name_1"), int(_num(core.get("sub_stat_level_1")))),
        (core.get("sub_stat_name_2"), int(_num(core.get("sub_stat_level_2")))),
    )
    for name, steps in rows:
        unit = _HEXA_UNIT.get(name or "")
        if not unit or not steps:
            continue
        key, per_step = unit
        if key == "main":
            mains = _JOB_STATS[cls][0]
            if cls == DEMON_AVENGER:
                s.hp_fixed += per_step * steps * _DA_HEXA_HP_PER_POINT
            elif cls == XENON:
                for st in mains:
                    s.nop[st] += per_step * steps * _XENON_HEXA_SHARE
            else:
                s.nop[mains[0]] += per_step * steps
        else:
            setattr(s, key, getattr(s, key) + per_step * steps)


def permanent_skill_text(effect: str | None) -> str:
    """The part of a grade-0 skill effect that is a permanent stat bonus ('' if none)."""
    effect = (effect or "").replace("\r", "")
    passive = _PASSIVE_BRACKET_RE.findall(effect)
    rest = _PASSIVE_BRACKET_RE.sub("", effect)
    if re.search(r"소비|동안", rest):
        return " / ".join(passive)
    lines = [line for line in rest.split("\n") if line.strip() and not _ACTIVE_RE.search(line)]
    return " / ".join(lines + passive)


def _skill_sheet(skill_doc: dict) -> Sheet:
    s = Sheet()
    blessing = 0.0
    for skill in skill_doc.get("character_skill") or []:
        name = skill.get("skill_name") or ""
        if int(_num(skill.get("skill_level"))) <= 0 or name in _CLASS_SKILLS:
            continue
        if name in _BLESSING_SKILLS:  # only the higher blessing applies
            tmp = Sheet()
            parse_effect(skill.get("skill_effect"), tmp)
            blessing = max(blessing, tmp.att)
        else:
            parse_effect(permanent_skill_text(skill.get("skill_effect")), s)
    s.att += blessing
    s.mag += blessing
    return s


# --------------------------------------------------------------- set effects

_set_table_cache: dict | None = None


def load_set_table() -> dict:
    """Set membership and option texts (app/assets/maple_sets.json)."""
    global _set_table_cache
    if _set_table_cache is None:
        try:
            _set_table_cache = json.loads(_SET_TABLE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _set_table_cache = {}
    return _set_table_cache


def set_counts(items: list[dict], table: dict) -> dict[str, int]:
    """Pieces worn per set, for the sets the table knows.

    Class armor sets are counted per job group ("에테르넬 세트(도적)"), because a
    Xenon can wear thief and pirate pieces at once and gets both sets.
    """
    counts: dict[str, int] = {}
    tokens = table.get("armor_group_tokens", {})
    armor: dict[str, set[str]] = {}  # family -> keys worn
    lucky = False
    weapon_member = None
    for item in items:
        name = item.get("item_name") or ""
        if item.get("item_equipment_slot") == "무기":
            # Nexon counts a Genesis/Destiny weapon as one Eternel piece, and as a
            # lucky item for the other class armor sets.
            weapon_member = next((v for k, v in table.get("weapon_member", {}).items() if k in name), None)
            if any(k in name for k in table.get("lucky_weapon_keywords", ())):
                lucky = True
                continue
        family = table.get("armor_prefix", {}).get(name.split(" ")[0])
        if family:
            group = next((g for t, g in tokens.items() if t in name), None)
            key = f"{family}({group})" if group else family
            armor.setdefault(family, set()).add(key)
            counts[key] = counts.get(key, 0) + 1
        for set_name in table.get("items", {}).get(name, ()):
            counts[set_name] = counts.get(set_name, 0) + 1
    if weapon_member:
        for key in armor.get(weapon_member) or {weapon_member}:
            counts[key] = counts.get(key, 0) + 1
    if lucky:
        # A lucky weapon counts as one more piece of a class armor set (or the Meister
        # set) that already has 3. Boss accessory sets do not take it.
        for family, keys in armor.items():
            if family == weapon_member:
                continue
            for key in keys:
                if counts[key] >= 3:
                    counts[key] += 1
        for set_name in table.get("lucky_named_sets", ()):
            if counts.get(set_name, 0) >= 3:
                counts[set_name] += 1
    return counts


def _set_sheet_from_table(items: list[dict], table: dict) -> Sheet:
    s = Sheet()
    for set_name, n in set_counts(items, table).items():
        family = re.sub(r"\(.+\)$", "", set_name)
        for count, text in (table.get("sets", {}).get(family) or {}).items():
            if int(count) <= n:
                parse_effect(text, s, hp="half")
    return s


def _set_sheet_from_api(set_doc: dict) -> Sheet:
    s = Sheet()
    for row in set_doc.get("set_effect") or []:
        for info in row.get("set_effect_info") or []:
            parse_effect(info.get("set_option"), s, hp="half")
    return s


# ------------------------------------------------------------------- formula

def _final_stat(sheet: Sheet, stat: str, level: int) -> float:
    base = sheet.flat[stat] + (level // 9) * sheet.per9[stat]
    return math.floor(base * (100.0 + sheet.pct[stat]) / 100.0) + sheet.nop[stat]


def _demon_avenger_main(sheet: Sheet) -> float:
    pure = sheet.hp_pure
    total = math.floor((pure + sheet.hp_half + sheet.hp_rest) * (1 + sheet.hp_pct / 100.0)) + sheet.hp_fixed
    return pure / _DA_PURE_DIVISOR + (total - pure) / _DA_EXTRA_DIVISOR


def _stat_term(sheet: Sheet, cls: str, level: int) -> float:
    mains, subs = _JOB_STATS[cls]
    if cls == XENON:
        # Xenon uses STR+DEX+LUK with the class constant 0.875 (x4 = 3.5).
        return sum(_final_stat(sheet, st, level) for st in mains) * 3.5 / 100.0
    main = _demon_avenger_main(sheet) if cls == DEMON_AVENGER else _final_stat(sheet, mains[0], level)
    sub = sum(_final_stat(sheet, st, level) for st in subs)
    return (main * 4 + sub) / 100.0


def _class_correction(cls: str, base: float) -> float:
    """Nexon multiplies Xenon and Demon Avenger by a constant that depends on the
    combat power itself. The bracket values are not published; these constants were
    fitted on ranking samples by the MapleDelta project (mapledelta.kr)."""
    if base <= 0:
        return 1.0
    if cls == XENON:
        if base >= 1e8:
            return 0.75
        return min(0.85, round(0.75 + 0.1 * math.log10(1e8 / base), 6))
    if cls == DEMON_AVENGER:
        return min(0.85, max(0.75, round(0.154 + 0.08 * math.log10(base), 6)))
    return 1.0


def combat_power(sheet: Sheet, cls: str, level: int) -> float:
    if cls in _MAGIC_CLASSES:
        power = math.floor(sheet.mag * (100.0 + sheet.mag_pct) / 100.0)
    else:
        power = math.floor(sheet.att * (100.0 + sheet.att_pct) / 100.0)
    value = (
        _stat_term(sheet, cls, level) * power
        * (100.0 + sheet.dmg + sheet.boss) * (135.0 + sheet.cd) * (100.0 + sheet.fd) / 1_000_000.0
    )
    return math.floor(value * _class_correction(cls, value))


# -------------------------------------------------------------------- result

@dataclass
class PresetPower:
    supported: bool
    reason: str = ""
    reported: int = 0            # Nexon's combat power for the active presets
    best: int = 0                # estimated combat power of the best combination
    best_presets: dict = field(default_factory=dict)     # {"item": 1, "hyper": 2, ...}
    current_presets: dict = field(default_factory=dict)
    calibration: float = 0.0     # reported / modelled for the active presets
    reliable: bool = True        # False when the calibration is outside the usual range


def _available(doc: dict, pattern: str, upto: int) -> list[int]:
    return [i for i in range(1, upto + 1) if doc.get(pattern.format(i))]


@dataclass
class _Model:
    """Everything needed to evaluate any preset combination of one character."""
    cls: str
    level: int
    reported: int
    current: dict
    options: dict
    common: Sheet
    parts: dict
    item_lists: dict           # item preset -> list of item dicts

    def sheet(self, combo: dict, extra: Sheet | None = None) -> Sheet:
        sheets = [self.common, *(self.parts[k][combo[k]] for k in self.parts)]
        return _merge(*sheets, *([extra] if extra else []))

    def power(self, combo: dict, extra: Sheet | None = None) -> float:
        return combat_power(self.sheet(combo, extra), self.cls, self.level)

    def combos(self):
        keys = list(self.options)
        for values in itertools.product(*(self.options[k] for k in keys)):
            yield dict(zip(keys, values))

    def best(self, extra: Sheet | None = None, item_extra: dict | None = None) -> tuple[dict, float]:
        """Best combination; `item_extra` maps item preset -> sheet added to that preset only."""
        best_combo, best_value = self.current, None
        for combo in self.combos():
            add = _merge(*(s for s in (extra, (item_extra or {}).get(combo["item"])) if s))
            value = self.power(combo, add)
            if best_value is None or value > best_value:
                best_combo, best_value = combo, value
        return best_combo, best_value or 0.0


def _build_model(docs: dict, now: datetime | None, set_table: dict | None) -> _Model | PresetPower:
    basic = docs.get("character/basic") or {}
    cls, level = basic.get("character_class") or "", int(_num(basic.get("character_level")))
    stat = {r["stat_name"]: r["stat_value"] for r in (docs.get("character/stat") or {}).get("final_stat") or []}
    reported = int(_num(stat.get("전투력")))
    if cls not in _JOB_STATS:
        return PresetPower(False, f"{cls or '알 수 없는 직업'}은(는) 계산을 지원하지 않습니다.", reported=reported)
    if not reported:
        return PresetPower(False, "넥슨이 전투력을 주지 않았습니다.")

    table = set_table if set_table is not None else load_set_table()
    item_doc = docs.get("character/item-equipment") or {}
    hyper_doc = docs.get("character/hyper-stat") or {}
    ability_doc = docs.get("character/ability") or {}
    raider_doc = docs.get("user/union-raider") or {}
    set_doc = docs.get("character/set-effect") or {}

    current = {
        "item": int(_num(item_doc.get("preset_no"))) or None,
        "hyper": int(_num(hyper_doc.get("use_preset_no"))) or 1,
        "ability": int(_num(ability_doc.get("preset_no"))) or None,
        "union": int(_num(raider_doc.get("use_preset_no"))) or None,
    }
    options = {
        "item": _available(item_doc, "item_equipment_preset_{}", 3) or [current["item"]],
        "hyper": _available(hyper_doc, "hyper_stat_preset_{}", 3) or [current["hyper"]],
        "ability": _available(ability_doc, "ability_preset_{}", 3) or [current["ability"]],
        "union": union_presets(raider_doc) or [current["union"]],
    }
    for key, values in options.items():
        if current[key] not in values:
            values.append(current[key])

    current_items = equipment_items(item_doc, None)
    # Set effects of the worn equipment come straight from the API. For another
    # preset the table gives the difference: (table for that preset) - (table for
    # the worn items). Sets the table does not know (cash, pet...) stay as they are.
    api_sets = _set_sheet_from_api(set_doc)
    table_sets_now = _set_sheet_from_table(current_items, table)
    item_lists = {}

    def item_part(preset):
        if preset == current["item"]:
            item_lists[preset] = current_items
            return _merge(_items_sheet(current_items, cls), api_sets, _title_sheet(item_doc, None, now))
        items = equipment_items(item_doc, preset)
        item_lists[preset] = items
        sets = _merge(api_sets, _set_sheet_from_table(items, table), _negate(table_sets_now))
        return _merge(_items_sheet(items, cls), sets, _title_sheet(item_doc, preset, now))

    parts = {
        "item": {p: item_part(p) for p in options["item"]},
        "hyper": {p: _hyper_sheet(hyper_doc, p) for p in options["hyper"]},
        "ability": {p: _ability_sheet(ability_doc, p, _ap_stats(docs)) for p in options["ability"]},
        "union": {p: _union_sheet(raider_doc, p) for p in options["union"]},
    }
    return _Model(cls, level, reported, current, options, _common_sheet(docs, cls, level, now), parts, item_lists)


def _calibrate(model: _Model) -> tuple[float, bool] | None:
    modelled = model.power(model.current)
    if modelled <= 0:
        return None
    calibration = model.reported / modelled
    # Outside the usual range, Nexon's stat document was taken in a different state
    # than the other documents (it lags behind), so the usual ratio is used instead.
    low, high, typical = _CALIBRATION_BY_CLASS.get(model.cls, _CALIBRATION_DEFAULT)
    if low <= calibration <= high:
        return calibration, True
    return typical, False


def best_preset_power(docs: dict, now: datetime | None = None, set_table: dict | None = None) -> PresetPower:
    model = _build_model(docs, now, set_table)
    if isinstance(model, PresetPower):
        return model
    cal = _calibrate(model)
    if cal is None:
        return PresetPower(False, "장비 정보가 비어 있어 계산할 수 없습니다.", reported=model.reported)
    calibration, reliable = cal
    best_combo, best_value = model.best()
    if model.power(model.current) >= best_value:
        best_combo = model.current
    best = model.reported if best_combo == model.current and reliable else int(best_value * calibration)
    return PresetPower(
        True, reported=model.reported, best=max(best, model.reported), best_presets=best_combo,
        current_presets=model.current, calibration=calibration, reliable=reliable,
    )


# ------------------------------------------------------------ what-if & tables

def effect_sheet(lines: list[str] | None) -> Sheet:
    """Item-style option lines ("공격력 +12%", "보스 몬스터 데미지 +40%") as a sheet."""
    s = Sheet()
    for line in lines or []:
        parse_effect(line, s, hp="half")
    return s


@dataclass
class WhatIf:
    supported: bool
    reason: str = ""
    before: int = 0
    after: int = 0
    before_presets: dict = field(default_factory=dict)
    after_presets: dict = field(default_factory=dict)
    removed_items: list = field(default_factory=list)

    @property
    def change_pct(self) -> float:
        return (self.after / self.before - 1) * 100 if self.before else 0.0


def what_if(docs: dict, add: list[str] | None = None, remove: list[str] | None = None,
            drop_slot: str | None = None, now: datetime | None = None, set_table: dict | None = None) -> WhatIf:
    """Best-preset combat power before and after adding / removing option lines.

    `drop_slot` removes the item in that equipment slot (e.g. "모자") from every
    equipment preset first, so `add` can describe its replacement. Set effects of
    the dropped item are not removed (the table would need the new item's set)."""
    model = _build_model(docs, now, set_table)
    if isinstance(model, PresetPower):
        return WhatIf(False, model.reason)
    cal = _calibrate(model)
    if cal is None:
        return WhatIf(False, "장비 정보가 비어 있어 계산할 수 없습니다.")
    calibration, _ = cal
    before_combo, before_value = model.best()
    extra = _merge(effect_sheet(add), _negate(effect_sheet(remove)))
    item_extra, removed = {}, []
    if drop_slot:
        for preset, items in model.item_lists.items():
            hit = [i for i in items if (i.get("item_equipment_slot") or "") == drop_slot]
            if hit:
                removed.extend(i.get("item_name") for i in hit if preset == before_combo["item"])
                item_extra[preset] = _negate(_merge(*(_merge(_item_sheet(i), _weapon_normalisation(i, model.cls))
                                                      for i in hit)))
    after_combo, after_value = model.best(extra, item_extra)
    return WhatIf(
        True, before=int(before_value * calibration), after=int(after_value * calibration),
        before_presets=before_combo, after_presets=after_combo, removed_items=removed,
    )


# Option increments compared in the conversion table: label, how to apply, size.
_EQUIVALENT_ROWS = (
    ("공격력(마력) +1", "power", 1),
    ("공격력(마력) +1%", "power_pct", 1),
    ("주스탯 +1%", "main_pct", 1),
    ("올스탯 +1%", "all_pct", 1),
    ("보스 몬스터 데미지 +1%", "boss", 1),
    ("데미지 +1%", "dmg", 1),
    ("크리티컬 데미지 +1%", "cd", 1),
    ("최종 데미지 +1%", "fd", 1),
)


def _bump(sheet: Sheet, cls: str, kind: str, size: float) -> Sheet:
    s = Sheet()
    mains = [m for m in _JOB_STATS[cls][0] if m in STATS]
    if kind in ("main", "main_flat"):
        if cls == DEMON_AVENGER:
            if kind == "main":
                s.hp_fixed += size
            else:
                s.hp_rest += size
        for m in mains:
            (s.nop if kind == "main" else s.flat)[m] += size
    elif kind == "power":
        if cls in _MAGIC_CLASSES:
            s.mag += size
        else:
            s.att += size
    elif kind == "power_pct":
        if cls in _MAGIC_CLASSES:
            s.mag_pct += size
        else:
            s.att_pct += size
    elif kind == "main_pct":
        if cls == DEMON_AVENGER:
            s.hp_pct += size
        for m in mains:
            s.pct[m] += size
    elif kind == "all_pct":
        for m in STATS:
            s.pct[m] += size
        if cls == DEMON_AVENGER:
            s.hp_pct += 0  # all stat % does not raise HP
    else:
        setattr(s, kind, getattr(s, kind) + size)
    return s


def stat_equivalents(docs: dict, now: datetime | None = None, set_table: dict | None = None) -> dict:
    """How much main stat each option is worth for this character's best preset.

    Returns {"unit": "DEX", "rows": [(label, fixed main stat, %-scaled main stat, % combat power)]}.
    "Fixed" main stat is not scaled by stat % (symbols, union); "%-scaled" is the kind
    on equipment that stat % multiplies. Xenon's unit is each of STR/DEX/LUK;
    Demon Avenger's is max HP."""
    model = _build_model(docs, now, set_table)
    if isinstance(model, PresetPower):
        return {"supported": False, "reason": model.reason}
    combo, base = model.best()
    if base <= 0:
        return {"supported": False, "reason": "장비 정보가 비어 있어 계산할 수 없습니다."}
    cls = model.cls
    step = 1000 if cls == DEMON_AVENGER else 100
    sheet = model.sheet(combo)
    def gain(kind, size):
        return combat_power(_merge(sheet, _bump(sheet, cls, kind, size)), cls, model.level) - base

    per_fixed = gain("main", step) / step
    per_flat = gain("main_flat", step) / step
    rows = []
    for label, kind, size in _EQUIVALENT_ROWS:
        if cls == XENON and kind == "main_pct":
            continue  # Xenon has no single main stat; 올스탯 % covers it
        g = gain(kind, size)
        rows.append((label, g / per_fixed if per_fixed > 0 else 0.0,
                     g / per_flat if per_flat > 0 else 0.0, g / base * 100))
    unit = {XENON: "STR·DEX·LUK 각각", DEMON_AVENGER: "최대 HP"}.get(cls, _JOB_STATS[cls][0][0])
    return {"supported": True, "unit": unit, "rows": rows, "presets": combo}


def growth_summary(now_docs: dict, past_docs: dict, now: datetime | None = None,
                   set_table: dict | None = None) -> dict:
    """Best-preset combat power and a few progress markers at two dates."""
    def snap(docs):
        stat = {r["stat_name"]: r["stat_value"] for r in (docs.get("character/stat") or {}).get("final_stat") or []}
        basic = docs.get("character/basic") or {}
        power = best_preset_power(docs, now, set_table)
        return {
            "date": (basic.get("date") or "")[:10],
            "level": int(_num(basic.get("character_level"))),
            "exp_rate": basic.get("character_exp_rate"),
            "reported": int(_num(stat.get("전투력"))),
            "best": power.best if power.supported else 0,
            "star_force": int(_num(stat.get("스타포스"))),
            "arcane": int(_num(stat.get("아케인포스"))),
            "authentic": int(_num(stat.get("어센틱포스"))),
        }
    return {"now": snap(now_docs), "past": snap(past_docs)}


def _merge(*sheets: Sheet) -> Sheet:
    out = Sheet()
    for s in sheets:
        out.add(s)
    return out


def _negate(sheet: Sheet) -> Sheet:
    out = Sheet()
    for name in _DICT_FIELDS:
        src, dst = getattr(sheet, name), getattr(out, name)
        for st in STATS:
            dst[st] = -src[st]
    for name in _NUM_FIELDS:
        setattr(out, name, -getattr(sheet, name))
    return out
