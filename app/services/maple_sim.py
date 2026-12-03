"""MapleStory (KMS) star force and potential simulators. No LLM: pure math.

Two answers for each:
  - expected value: exact means plus luck percentiles (10/50/90%)
  - one run ("돌려"): one sampled attempt to the goal, placed among the percentiles

Sources (checked 2026-12-03):
  Star force probabilities: Update 1.2.401 (2025-03-20, News/Update/767) for 15★+;
    0~14★ base rates as displayed in game. Star catch was removed in 1.2.413
    (2026-03-19, Update/799) and its x1.05 success bonus now always applies.
  Star force cost: community formula (jini520/maple-routine, itemrice) that
    reproduces every published cost; Nexon does not publish it.
  Destroy (Update/799): the item becomes a trace with the star it had before the
    attempt (22 if it broke at 23★+); full recovery needs spare copies of the item.
    Recovery mesos are not published, so they are not counted.
  Potential: tier-up rates, pity and line-2/3 prime chances from
    maplestory.nexon.com/Guide/OtherProbability/cube/black and /addi; option tables
    in app/assets/maple_cube_rates.json (scripts/fetch_cube_rates.py); meso reset
    costs from Update/737 (2024-01-25) and Update/746 (2024-06-20).
"""

from __future__ import annotations

import json
import math
import random
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import numpy as np

EOK = 100_000_000


def fmt_meso(v: float) -> str:
    """3,215,000,000 -> '32.2억', 45,000,000 -> '4,500만', 2.2e12 -> '2.2조'."""
    if v >= 10_000 * EOK:
        return f"{v / (10_000 * EOK):,.1f}조".replace(".0조", "조")
    if v >= EOK:
        e = v / EOK
        return f"{e:,.0f}억" if e >= 1000 else f"{e:,.1f}억".replace(".0억", "억")
    return f"{v / 10_000:,.0f}만"


def _pct(v: float) -> str:
    if v >= 1:
        return f"{v:.1f}%".replace(".0%", "%")
    return f"{v:.2g}%"


# ---------------------------------------------------------------- star force

# Base success / destroy (%) per current star. 0~14 never break.
_SF_BASE = {
    0: (95, 0), 1: (90, 0), 2: (85, 0), 3: (85, 0), 4: (80, 0), 5: (75, 0), 6: (70, 0),
    7: (65, 0), 8: (60, 0), 9: (55, 0), 10: (50, 0), 11: (45, 0), 12: (40, 0), 13: (35, 0),
    14: (30, 0), 15: (30, 2.1), 16: (30, 2.1), 17: (15, 6.8), 18: (15, 6.8), 19: (15, 8.5),
    20: (30, 10.5), 21: (15, 12.75), 22: (15, 17), 23: (10, 18), 24: (10, 18), 25: (10, 18),
    26: (7, 18.6), 27: (5, 19), 28: (3, 19.4), 29: (1, 19.8),
}
_SF_DIV = {**{s: 36 for s in range(10)}, 10: 571, 11: 314, 12: 214, 13: 157, 14: 107,
           15: 200, 16: 200, 17: 150, 18: 70, 19: 45, 20: 200, 21: 125,
           **{s: 200 for s in range(22, 30)}}
PREVENT_STARS = (15, 16, 17)
MVP_DISCOUNT = {"브론즈": 0.0, "실버": 0.03, "골드": 0.05, "다이아": 0.10, "레드": 0.10, "블랙": 0.10}
# Spare copies needed for a full recovery, by the trace's star value (Update/799).
_SPARES = {19: 2, 20: 2, 21: 3, 22: 4}


def max_stars(level: int) -> int:
    for lim, stars in ((94, 5), (107, 8), (117, 10), (127, 15), (137, 20)):
        if level <= lim:
            return stars
    return 30


def sf_base_cost(level: int, star: int) -> int:
    exp = 1 if star < 10 else 2.7
    return int(round((1000 + level ** 3 * (star + 1) ** exp / _SF_DIV[star]) / 100) * 100)


@dataclass
class SFOptions:
    prevent: bool = False        # 파괴 방지 at 15~17★ (+200% of the base cost)
    shining: bool = False        # 샤이닝 스타포스: cost -30%, destroy x0.7 at 21★ or below
    destroy_down: bool = False   # 썬데이 "21성 이하 파괴 확률 30% 감소" without the discount
    mvp: str = ""                # 실버/골드/다이아...: discount at 16★ or below
    basic_recovery: bool = False  # recover to 12★ with one spare instead of a full recovery


def sf_step(level: int, star: int, o: SFOptions) -> tuple[float, float, float]:
    """(success, destroy, meso) of one attempt at `star`."""
    bs, bd = _SF_BASE[star]
    p = bs * 1.05 / 100
    d = bd / 100 * (1 - p) / (1 - bs / 100) if bd else 0.0
    if (o.shining or o.destroy_down) and star <= 21:
        d *= 0.7
    base = sf_base_cost(level, star)
    cost = base * (1 - 0.30 if o.shining else 1)
    if star <= 16 and o.mvp:
        # How MVP stacks with the event discount is not published; applied on top.
        cost *= 1 - MVP_DISCOUNT.get(o.mvp, 0)
    if o.prevent and star in PREVENT_STARS:
        d = 0.0
        cost += 2 * base  # the surcharge gets no event discount
    return p, d, math.floor(cost)


def _after_destroy(star: int, o: SFOptions) -> tuple[int, int]:
    """(star after recovery, spare copies used)."""
    if o.basic_recovery:
        return 12, 1
    trace = min(star, 22)
    return trace, _SPARES.get(trace, 1)


def sf_expected(level: int, start: int, target: int, o: SFOptions) -> tuple[float, float, float]:
    """Exact (mesos, attempts, destroys) means via the absorbing Markov chain."""
    states = list(range(start if not o.basic_recovery else min(start, 12), target))
    if o.basic_recovery:
        states = list(range(min(start, 12), target))
    idx = {s: i for i, s in enumerate(states)}
    n = len(states)
    a = np.eye(n)
    rhs = np.zeros((n, 3))
    for s in states:
        p, d, c = sf_step(level, s, o)
        i = idx[s]
        if s + 1 < target:
            a[i, idx[s + 1]] -= p
        if d:
            back, _ = _after_destroy(s, o)
            a[i, idx[back]] -= d
        a[i, i] -= 1 - p - d  # keep
        rhs[i] = (c, 1.0, d)
    sol = np.linalg.solve(a, rhs)
    m, t, k = sol[idx[start]]
    return float(m), float(t), float(k)


def sf_run(level: int, start: int, target: int, o: SFOptions, rng: random.Random,
           limit: int = 2_000_000) -> dict:
    star, meso, tries, destroys, spares = start, 0.0, 0, 0, 0
    steps = {s: sf_step(level, s, o) for s in range(min(start, 12), target)}
    while star < target and tries < limit:
        p, d, c = steps[star]
        meso += c
        tries += 1
        r = rng.random()
        if r < p:
            star += 1
        elif r < p + d:
            destroys += 1
            star, used = _after_destroy(star, o)
            spares += used
    return {"meso": meso, "tries": tries, "destroys": destroys, "spares": spares,
            "done": star >= target}


def sf_samples(level: int, start: int, target: int, o: SFOptions, n: int = 4000,
               max_steps: int = 300_000, seed: int | None = None) -> np.ndarray | None:
    """Mesos of n runs, vectorised. None if some runs would not finish in max_steps."""
    rng = np.random.default_rng(seed)
    lo = min(start, 12)
    span = target - lo
    p = np.zeros(span); d = np.zeros(span); c = np.zeros(span); back = np.zeros(span, dtype=int)
    for s in range(lo, target):
        p[s - lo], d[s - lo], c[s - lo] = sf_step(level, s, o)
        back[s - lo] = _after_destroy(s, o)[0] - lo
    star = np.full(n, start - lo)
    meso = np.zeros(n)
    active = np.arange(n)
    for _ in range(max_steps):
        if active.size == 0:
            return meso
        st = star[active]
        meso[active] += c[st]
        r = rng.random(active.size)
        up = r < p[st]
        boom = (~up) & (r < p[st] + d[st])
        st = np.where(up, st + 1, np.where(boom, back[st], st))
        star[active] = st
        active = active[st < span]
    return None


def _luck_line(samples: np.ndarray | None) -> str:
    if samples is None:
        return ""
    q10, q50, q90 = np.percentile(samples, [10, 50, 90])
    return (f"운 구간: 상위 10% {fmt_meso(q10)} · 중간 {fmt_meso(q50)} · "
            f"하위 10% {fmt_meso(q90)}")


def _sf_label(level: int, start: int, target: int, o: SFOptions) -> str:
    opts = [x for x, on in (("파괴방지", o.prevent), ("샤이닝", o.shining),
                            ("파괴30%감소", o.destroy_down and not o.shining),
                            (f"MVP {o.mvp}", bool(o.mvp)), ("12성 복구", o.basic_recovery)) if on]
    return f"{level}제 {start}→{target}성" + (f" ({', '.join(opts)})" if opts else "")


def starforce_report(level: int, start: int, target: int, o: SFOptions | None = None,
                     one_run: bool = False, seed: int | None = None) -> str:
    o = o or SFOptions()
    top = max_stars(level)
    if not 0 <= start < target:
        return "목표 성이 현재 성보다 커야 해요. 예: !스타포스 250제 17 22"
    if target > top:
        return f"{level}제 장비는 최대 {top}성까지예요."
    mean, tries, booms = sf_expected(level, start, target, o)
    # Percentiles need every sampled run to finish; skip them for huge goals (22→30).
    samples = sf_samples(level, start, target, o, seed=seed) if tries <= 20_000 else None
    head = f"[스타포스] {_sf_label(level, start, target, o)}"
    spare_note = "복구 메소 제외, 파괴 시 같은 장비 필요" if booms > 0.001 else ""
    lines = [head]
    if one_run:
        run = sf_run(level, start, target, o, random.Random(seed))
        if not run["done"]:
            return head + "\n너무 오래 걸려서 중간에 멈췄어요. 목표를 낮춰 보세요."
        lines.append(f"이번 한 판: {run['tries']:,}번 눌러서 {fmt_meso(run['meso'])}")
        if run["destroys"]:
            lines.append(f"파괴 {run['destroys']:,}번 (복구용 장비 {run['spares']:,}개)")
        else:
            lines.append("파괴 없이 성공")
        if samples is not None:
            rank = float((samples < run["meso"]).mean() * 100)
            lines.append(f"운: 상위 {max(rank, 0.1):.0f}% (평균 {fmt_meso(mean)})")
        else:
            lines.append(f"평균은 {fmt_meso(mean)}")
    else:
        lines.append(f"평균 {fmt_meso(mean)} · {tries:,.0f}번 · 파괴 {booms:,.2f}번")
        luck = _luck_line(samples)
        if luck:
            lines.append(luck)
    if spare_note:
        lines.append(f"※ {spare_note}")
    return "\n".join(lines)


# ---------------------------------------------------------------- potential

TIER_NAMES = {1: "레어", 2: "에픽", 3: "유니크", 4: "레전드리"}
TIER_BY_NAME = {v: k for k, v in TIER_NAMES.items()} | {"레전": 4, "유닉": 3, "에픽": 2, "레어": 1}

# meso reset costs by wear level band: (max level, {tier: cost})
_MAIN_COST = [(159, (4_000_000, 16_000_000, 34_000_000, 40_000_000)),
              (199, (4_250_000, 17_000_000, 36_125_000, 42_500_000)),
              (249, (4_500_000, 18_000_000, 38_250_000, 45_000_000)),
              (300, (5_000_000, 20_000_000, 42_500_000, 50_000_000))]
_ADDI_COST = [(159, (9_750_000, 27_300_000, 66_300_000, 78_000_000)),
              (199, (10_375_000, 29_050_000, 70_550_000, 83_000_000)),
              (249, (11_000_000, 30_800_000, 74_800_000, 88_000_000)),
              (300, (12_250_000, 34_300_000, 83_300_000, 98_000_000))]


@dataclass(frozen=True)
class PotentialKind:
    key: str            # table prefix in maple_cube_rates.json
    label: str
    tier_up: dict       # tier -> chance to go up one tier
    pity: dict          # tier -> guaranteed by this attempt
    costs: list


POTENTIAL_KINDS = {
    "윗잠": PotentialKind("black", "잠재능력", {1: 0.150000001275, 2: 0.035, 3: 0.014},
                         {1: 10, 2: 42, 3: 107}, _MAIN_COST),
    "에디": PotentialKind("addi", "에디셔널", {1: 0.02381, 2: 0.009804, 3: 0.007},
                         {1: 62, 2: 152, 3: 214}, _ADDI_COST),
    # Weapon soul potential (Update/813, 2026-09-17): meso only, same cost at every level.
    "소울": PotentialKind("soul", "소울 잠재", {1: 0.015, 2: 0.005875, 3: 0.003322},
                         {1: 100, 2: 256, 3: 451},
                         [(999, (20_000_000, 40_000_000, 65_000_000, 88_000_000))]),
}
KIND_ALIASES = {"윗잠": "윗잠", "잠재": "윗잠", "잠재능력": "윗잠", "블랙": "윗잠", "블큐": "윗잠",
                "에디": "에디", "에디셔널": "에디", "아랫잠": "에디", "에디잠": "에디",
                "소울": "소울", "소울잠재": "소울", "소잠": "소울"}

PART_ALIASES = {
    "무기": 1, "엠블렘": 2, "엠블": 2, "보조": 3, "보조무기": 3, "포스실드": 4, "소울링": 4,
    "방패": 5, "모자": 6, "상의": 7, "한벌옷": 8, "한벌": 8, "하의": 9, "신발": 10,
    "장갑": 11, "망토": 12, "벨트": 13, "어깨": 14, "어깨장식": 14, "얼굴장식": 15, "얼장": 15,
    "눈장식": 16, "눈장": 16, "귀고리": 17, "귀걸이": 17, "반지": 18, "펜던트": 19, "펜던": 19,
    "기계심장": 20, "하트": 20, "심장": 20,
}

# goal stat -> (regexes whose group 1 is the value); main stats also count 올스탯 %.
_STAT_RULES: dict[str, list[str]] = {
    "STR%": [r"^STR \+(\d+)%$", r"^올스탯 \+(\d+)%$"],
    "DEX%": [r"^DEX \+(\d+)%$", r"^올스탯 \+(\d+)%$"],
    "INT%": [r"^INT \+(\d+)%$", r"^올스탯 \+(\d+)%$"],
    "LUK%": [r"^LUK \+(\d+)%$", r"^올스탯 \+(\d+)%$"],
    "올스탯%": [r"^올스탯 \+(\d+)%$"],
    "HP%": [r"^최대 HP \+(\d+)%$"],
    "공격력%": [r"^공격력 \+(\d+)%$"],
    "마력%": [r"^마력 \+(\d+)%$"],
    "데미지%": [r"^데미지 \+(\d+)%$"],
    "크뎀": [r"^크리티컬 데미지 \+(\d+)%$"],
    "크확": [r"^크리티컬 확률 \+(\d+)%$"],
    "보공": [r"^보스 몬스터 데미지 \+(\d+)%$"],
    "방무": [r"^몬스터 방어율 무시 \+(\d+)%$"],
    "쿨감": [r"^스킬 재사용 대기시간 -(\d+)초$"],
    "메획": [r"^메소 획득량 \+(\d+)%$"],
    "드롭": [r"^아이템 드롭률 \+(\d+)%$"],
    "공격력": [r"^공격력 \+(\d+)$"],
    "마력": [r"^마력 \+(\d+)$"],
}
STAT_ALIASES = {
    "str": "STR%", "힘": "STR%", "dex": "DEX%", "덱스": "DEX%", "int": "INT%", "인트": "INT%",
    "luk": "LUK%", "럭": "LUK%", "올스탯": "올스탯%", "올스": "올스탯%", "hp": "HP%", "체력": "HP%",
    "공": "공격력%", "공퍼": "공격력%", "공격력%": "공격력%", "마": "마력%", "마퍼": "마력%",
    "마력%": "마력%", "뎀": "데미지%", "데미지": "데미지%", "뎀퍼": "데미지%",
    "크뎀": "크뎀", "크리티컬데미지": "크뎀", "크확": "크확", "크리티컬확률": "크확",
    "보공": "보공", "보스": "보공", "보스데미지": "보공", "방무": "방무", "방어율무시": "방무",
    "쿨감": "쿨감", "쿨타임": "쿨감", "재사용": "쿨감", "메획": "메획", "메소": "메획",
    "드롭": "드롭", "드랍": "드롭", "아드": "드롭", "공격력": "공격력", "마력": "마력",
}


def norm_stat(name: str) -> str | None:
    key = re.sub(r"\s+", "", name).lower()
    if key in STAT_ALIASES:
        return STAT_ALIASES[key]
    for k, v in STAT_RULES_UPPER.items():
        if key == k.lower():
            return v
    return None


STAT_RULES_UPPER = {k: k for k in _STAT_RULES}


@dataclass
class Goal:
    stat: str              # key of _STAT_RULES
    lines: int = 0         # at least this many matching lines
    total: float = 0       # and/or at least this sum of values

    def label(self) -> str:
        parts = []
        if self.lines:
            parts.append(f"{self.lines}줄")
        if self.total:
            unit = "초" if self.stat == "쿨감" else ("" if self.stat in ("공격력", "마력") else "%")
            parts.append(f"{self.total:g}{unit} 이상")
        return f"{self.stat.rstrip('%')} {' '.join(parts)}".strip()


def _value(option: str, stat: str) -> float | None:
    for pat in _STAT_RULES[stat]:
        m = re.match(pat, option)
        if m:
            return float(m.group(1))
    return None


@lru_cache(maxsize=1)
def _cube_data() -> dict:
    path = Path(__file__).resolve().parent.parent / "assets" / "maple_cube_rates.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _bracket(level: int) -> str:
    return "201-250" if level > 200 else "120-200"


def cube_table(kind: PotentialKind, tier: int, part: int, level: int, stage: int = 4) -> dict | None:
    tables = _cube_data()["tables"]
    if kind.key == "soul":
        return tables.get(f"soul|{tier}|{stage}")
    return (tables.get(f"{kind.key}|{tier}|{part}|{_bracket(level)}")
            or tables.get(f"{kind.key}|{tier}|{part}|120-200"))


def _group(option: str) -> str:
    if option.startswith("<쓸만한") or option.startswith("피격 후 무적시간"):
        return "A"  # at most one line
    if option.startswith("피격 시"):
        return "B"  # at most two lines
    return ""


_CAPS = {"A": 1, "B": 2}


def _line_dist(table: list, taken: dict[str, int]) -> list[tuple[str, float]]:
    """Options of one line with Nexon's caps: capped groups are redrawn
    (their share spread over the rest)."""
    rows = [(o, p) for o, p in table if not (_group(o) and taken.get(_group(o), 0) >= _CAPS[_group(o)])]
    total = sum(p for _, p in rows)
    return [(o, p / total) for o, p in rows] if total else []


def combos(table: dict):
    """Yield (prob, (line1, line2, line3)) over every combination."""
    for o1, p1 in _line_dist(table["l1"], {}):
        t1 = {_group(o1): 1} if _group(o1) else {}
        for o2, p2 in _line_dist(table["l2"], t1):
            t2 = dict(t1)
            if _group(o2):
                t2[_group(o2)] = t2.get(_group(o2), 0) + 1
            for o3, p3 in _line_dist(table["l3"], t2):
                yield p1 * p2 * p3, (o1, o2, o3)


def meets(lines: tuple[str, ...], goals: list[Goal]) -> bool:
    for g in goals:
        vals = [v for v in (_value(o, g.stat) for o in lines) if v is not None]
        if g.lines and len(vals) < g.lines:
            return False
        if g.total and sum(vals) < g.total:
            return False
    return True


def hit_chance(table: dict, goals: list[Goal]) -> tuple[float, list]:
    """Exact chance that one reset meets every goal, and the successful combos."""
    hits = [(p, c) for p, c in combos(table) if meets(c, goals)]
    return sum(p for p, _ in hits), hits


def reset_cost(kind: PotentialKind, tier: int, level: int) -> int:
    for lim, costs in kind.costs:
        if level <= lim:
            return costs[tier - 1]
    return kind.costs[-1][1][tier - 1]


def tier_up_expected(kind: PotentialKind, tier: int, level: int) -> tuple[float, float]:
    """(expected attempts, expected mesos) to go up from `tier` with pity."""
    r, n = kind.tier_up[tier], kind.pity[tier]
    tries = sum((1 - r) ** k for k in range(n))
    return tries, tries * reset_cost(kind, tier, level)


def _tier_up_sample(r: float, n: int, rng: random.Random) -> int:
    for k in range(1, n + 1):
        if rng.random() < r:
            return k
    return n


def _geometric(p: float, rng: random.Random) -> int:
    if p >= 1:
        return 1
    return max(1, math.ceil(math.log(1 - rng.random()) / math.log(1 - p)))


@dataclass
class CubeQuery:
    kind: str = "윗잠"
    part: int = 11
    level: int = 200
    tier: int = 4
    start_tier: int | None = None
    goals: list[Goal] = field(default_factory=list)
    stage: int = 4  # soul potential: 소울 증폭 단계 1~4


def _cube_label(q: CubeQuery) -> str:
    parts = _cube_data()["parts"]
    kind = POTENTIAL_KINDS[q.kind]
    start = f"{TIER_NAMES[q.start_tier]}→" if q.start_tier and q.start_tier < q.tier else ""
    if kind.key == "soul":
        return f"무기 소울 잠재 (증폭 {q.stage}단계) {start}{TIER_NAMES[q.tier]}"
    return f"{parts[str(q.part)]} {q.level}제 {kind.label} {start}{TIER_NAMES[q.tier]}"


def _cube_costs(q: CubeQuery, rng: random.Random, n: int, p: float) -> np.ndarray:
    kind = POTENTIAL_KINDS[q.kind]
    out = np.zeros(n)
    final_cost = reset_cost(kind, q.tier, q.level)
    for i in range(n):
        total = 0.0
        for t in range(q.start_tier or q.tier, q.tier):
            total += _tier_up_sample(kind.tier_up[t], kind.pity[t], rng) * reset_cost(kind, t, q.level)
        if p > 0:
            total += _geometric(p, rng) * final_cost
        out[i] = total
    return out


def cube_report(q: CubeQuery, one_run: bool = False, seed: int | None = None) -> str:
    kind = POTENTIAL_KINDS[q.kind]
    table = cube_table(kind, q.tier, q.part, q.level, q.stage)
    head = f"[큐브] {_cube_label(q)}"
    if table is None:
        return head + "\n이 부위·등급의 확률표가 없어요."
    rng = random.Random(seed)
    climb_tries = climb_meso = 0.0
    for t in range(q.start_tier or q.tier, q.tier):
        a, m = tier_up_expected(kind, t, q.level)
        climb_tries += a
        climb_meso += m
    lines = [head]
    if q.goals:
        p, hits = hit_chance(table, q.goals)
        lines.append("목표: " + ", ".join(g.label() for g in q.goals))
        if p <= 0:
            lines.append("이 부위·등급에서는 나올 수 없는 조합이에요.")
            return "\n".join(lines)
    else:
        p, hits = 0.0, []
        if not climb_tries:
            return head + "\n목표 옵션이나 시작 등급을 알려 주세요. 예: !큐브 장갑 200 크뎀2줄"
    cost = reset_cost(kind, q.tier, q.level)
    exp_tries = climb_tries + (1 / p if p else 0)
    exp_meso = climb_meso + (cost / p if p else 0)
    samples = _cube_costs(q, rng, 3000, p)
    if one_run:
        run_rng = random.Random(seed)
        meso = 0.0
        tries = 0
        for t in range(q.start_tier or q.tier, q.tier):
            k = _tier_up_sample(kind.tier_up[t], kind.pity[t], run_rng)
            tries += k
            meso += k * reset_cost(kind, t, q.level)
        if p:
            k = _geometric(p, run_rng)
            tries += k
            meso += k * cost
        lines.append(f"이번 한 판: {tries:,}번 돌려서 {fmt_meso(meso)}")
        if hits:
            r = run_rng.random() * p
            acc = 0.0
            for hp, combo in hits:
                acc += hp
                if acc >= r:
                    lines.append("결과: " + " / ".join(combo))
                    break
        rank = float((samples < meso).mean() * 100)
        lines.append(f"운: 상위 {max(rank, 0.1):.0f}% (평균 {exp_tries:,.0f}번 · {fmt_meso(exp_meso)})")
    else:
        if p:
            lines.append(f"1번에 나올 확률 {_pct(p * 100)} (약 {1 / p:,.0f}번에 1번)")
        if climb_tries:
            lines.append(f"등급업까지 평균 {climb_tries:,.0f}번 · {fmt_meso(climb_meso)} (천장 포함)")
        if p:
            lines.append(f"{'합계 ' if climb_tries else ''}평균 {exp_tries:,.0f}번 · {fmt_meso(exp_meso)}"
                         f" ({TIER_NAMES[q.tier]} 1번 {fmt_meso(cost)})")
        lines.append(_luck_line(samples))
    lines.append("※ 메소 재설정 기준, 넥슨 공식 확률")
    return "\n".join(lines)


# ---------------------------------------------------------------- command parsing

_LEVEL_RE = re.compile(r"^(\d{2,3})(제|레벨|lv)?$", re.I)
_GOAL_RE = re.compile(r"^([A-Za-z가-힣%]+?)(\d+(?:\.\d+)?)?(줄|초|%)?$")


def parse_goal(token: str) -> Goal | None:
    """'크뎀2줄' -> lines 2, 'STR30' -> total 30, '쿨감4' -> total 4, '보공' -> 1 line."""
    m = _GOAL_RE.match(token)
    if not m:
        return None
    stat = norm_stat(m.group(1))
    if not stat:
        return None
    num = float(m.group(2)) if m.group(2) else 0
    if m.group(3) == "%" and stat + "%" in _STAT_RULES:
        stat += "%"    # '공격력36%' is the percent line, not flat attack
    if m.group(3) == "줄":
        return Goal(stat, lines=int(num) or 1)
    if num:
        return Goal(stat, total=num)
    return Goal(stat, lines=1)


def _sf_command(args: list[str]) -> str:
    usage = ("사용법: !스타포스 [장비레벨] [현재성] [목표성] (돌려)\n"
             "예: !스타포스 250제 17 22 / !스타포스 200 0 22 파방 샤이닝 돌려\n"
             "옵션: 파방(15~17성 파괴방지), 샤이닝, 파괴감소, MVP골드, 12성복구")
    nums = []
    o = SFOptions()
    one_run = False
    for a in args:
        m = re.match(r"^(\d+)(제|성|레벨)?$", a)
        if m:
            nums.append(int(m.group(1)))
        elif a in ("돌려", "돌리기", "한판", "시뮬"):
            one_run = True
        elif a in ("파방", "파괴방지"):
            o.prevent = True
        elif a in ("샤이닝", "샤타포스", "이벤트"):
            o.shining = True
        elif a in ("파괴감소", "썬데이"):
            o.destroy_down = True
        elif a in ("12성복구", "기본복구"):
            o.basic_recovery = True
        elif a.upper().startswith("MVP"):
            o.mvp = a[3:]
    if len(nums) != 3:
        return usage
    level, start, target = nums
    return starforce_report(level, start, target, o, one_run)


def _cube_command(args: list[str]) -> str:
    usage = ("사용법: !큐브 (윗잠|에디) [부위] [레벨] [목표옵션...] (돌려)\n"
             "예: !큐브 장갑 200 크뎀2줄 / !큐브 에디 무기 200 공격력%21 / !큐브 모자 250 쿨감4 돌려\n"
             "소울 잠재: !큐브 소울 4단계 보공2줄\n"
             "등급업: !큐브 장갑 200 유니크→레전드리")
    q = CubeQuery()
    one_run = False
    merged: list[str] = []
    for a in args:    # '공격력 36%' typed with a space -> '공격력36%'
        if merged and re.match(r"^\d+(?:\.\d+)?(줄|초|%)?$", a) and norm_stat(merged[-1]):
            merged[-1] += a
        else:
            merged.append(a)
    for a in merged:
        if a in KIND_ALIASES:
            q.kind = KIND_ALIASES[a]
        elif a in PART_ALIASES:
            q.part = PART_ALIASES[a]
        elif _LEVEL_RE.match(a):
            q.level = int(_LEVEL_RE.match(a).group(1))
        elif a in ("돌려", "돌리기", "한판", "시뮬"):
            one_run = True
        elif "→" in a or "->" in a:
            s, _, t = a.replace("->", "→").partition("→")
            if s in TIER_BY_NAME and t in TIER_BY_NAME:
                q.start_tier, q.tier = TIER_BY_NAME[s], TIER_BY_NAME[t]
        elif a in TIER_BY_NAME:
            q.tier = TIER_BY_NAME[a]
        elif re.match(r"^([1-4])단계$", a):
            q.stage = int(a[0])
        elif (g := parse_goal(a)) is not None:
            q.goals.append(g)
        else:
            return f"'{a}'는 모르는 옵션이에요.\n" + usage
    if not args:
        return usage
    return cube_report(q, one_run)


def handle_sim_command(name: str, args: list[str]) -> str | None:
    if name == "!스타포스":
        return _sf_command(args)
    if name == "!큐브":
        return _cube_command(args)
    return None
