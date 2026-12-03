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
    attempt (22 if it broke at 23★+); full recovery needs spare copies of the item
    and mesos, 12★ recovery one spare. Recovery mesos are not published; the table
    comes from starforce.site (see _RECOVERY_200).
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
    prevent: bool | None = None  # 파괴 방지 at 15~17★ (+200% of base); None = when cheaper
    shining: bool = False        # 샤이닝 스타포스: cost -30%, destroy x0.7 at 21★ or below
    destroy_down: bool = False   # 썬데이 "21성 이하 파괴 확률 30% 감소" without the discount
    mvp: str = ""                # 실버/골드/다이아...: discount at 16★ or below
    recovery: str = "자동"         # after a destroy: 흔적 (full), 12성 (one spare), 자동 (cheaper)
    spare_price: float = 0.0     # mesos per spare copy (노작) used to recover a destroyed item


def sf_step(level: int, star: int, o: SFOptions,
            prevent: bool | None = None) -> tuple[float, float, float]:
    """(success, destroy, meso) of one attempt at `star`; prevent defaults to o.prevent."""
    prevent = bool(o.prevent) if prevent is None else prevent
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
    if prevent and star in PREVENT_STARS:
        d = 0.0
        cost += 2 * base  # the surcharge gets no event discount
    return p, d, math.floor(cost)


# Mesos to recover a trace to its own star, for a 200-level item, by trace star.
# Nexon does not publish these; the values are starforce.site's table (2026-12-03),
# which matches every level it lists as level^3 scaling (130~250) and is 20% lower
# during the shining event.
_RECOVERY_200 = {15: 4.33e8, 16: 10.44e8, 17: 17.64e8, 18: 40.05e8, 19: 66.44e8,
                 20: 117.06e8, 21: 147.09e8, 22: 241.68e8}
RECOVERY_MODES = ("자동", "흔적", "12성")


def recovery_meso(level: int, trace: int, o: SFOptions) -> float:
    base = _RECOVERY_200.get(trace, 0.0) * (level / 200) ** 3
    return base * (0.8 if o.shining else 1.0)


def _recovery_options(level: int, star: int, o: SFOptions) -> dict[str, tuple[int, int, float]]:
    """Choices after a destroy at `star`: (star after recovery, spare copies, mesos)."""
    trace = min(star, 22)
    return {"흔적": (trace, _SPARES.get(trace, 1), recovery_meso(level, trace, o)),
            "12성": (12, 1, 0.0)}


# A plan maps each star to (step, recovery): step = (success, destroy, mesos) of one
# attempt with or without destroy prevention, recovery = (star after, spares, mesos)
# after a destroy there (None when it cannot break).
Plan = dict[int, tuple[tuple[float, float, float], tuple[int, int, float] | None, bool]]


def _actions(level: int, s: int, o: SFOptions):
    """Every (step, recovery, prevented) the player may pick at star s."""
    prevents = [o.prevent] if o.prevent is not None or s not in PREVENT_STARS else [False, True]
    out = []
    for pv in prevents:
        step = sf_step(level, s, o, prevent=pv)
        if step[1] <= 0:
            out.append((step, None, bool(pv)))
            continue
        opts = _recovery_options(level, s, o)
        kinds = [o.recovery] if o.recovery in ("흔적", "12성") else ["흔적", "12성"]
        out.extend((step, opts[k], bool(pv)) for k in kinds)
    return out


def _solve(lo: int, target: int, o: SFOptions, plan: Plan) -> tuple[np.ndarray, dict[int, int]]:
    """Expected (mesos incl. spares and recovery, attempts, destroys, spares) from each
    state in lo..target-1 when following `plan`."""
    states = list(range(lo, target))
    idx = {s: i for i, s in enumerate(states)}
    n = len(states)
    a = np.eye(n)
    rhs = np.zeros((n, 4))
    for s in states:
        (p, d, c), rec, _ = plan[s]
        i = idx[s]
        if s + 1 < target:
            a[i, idx[s + 1]] -= p
        used, meso = 0, 0.0
        if d:
            back, used, meso = rec
            a[i, idx[back]] -= d
        a[i, i] -= 1 - p - d  # keep
        rhs[i] = (c + d * (used * o.spare_price + meso), 1.0, d, d * used)
    return np.linalg.solve(a, rhs), idx


def sf_plan(level: int, lo: int, target: int, o: SFOptions) -> Plan:
    """The cheapest plan by expected mesos (policy iteration): destroy prevention at
    15~17★ and the recovery after each destroy are chosen per star unless forced."""
    acts = {s: _actions(level, s, o) for s in range(lo, target)}
    plan = {s: a[0] for s, a in acts.items()}
    for _ in range(30):
        sol, idx = _solve(lo, target, o, plan)
        v = sol[:, 0]
        nxt = lambda s: v[idx[s]] if s < target else 0.0  # noqa: E731
        changed = False
        for s, options in acts.items():
            def q(act):
                (p, d, c), rec, _ = act
                cost = c + p * nxt(s + 1) + (1 - p - d) * v[idx[s]]
                if d:
                    back, used, meso = rec
                    cost += d * (used * o.spare_price + meso + v[idx[back]])
                return cost
            best = min(options, key=q)
            if q(best) < q(plan[s]) - 1:
                plan[s] = best
                changed = True
        if not changed:
            break
    return plan


def sf_expected(level: int, start: int, target: int, o: SFOptions,
                plan: Plan | None = None) -> tuple[float, float, float, float]:
    """Exact (mesos, attempts, destroys, spares) means via the absorbing Markov chain.
    Mesos include spares at o.spare_price and the recovery mesos."""
    lo = min(start, 12)
    plan = plan if plan is not None else sf_plan(level, lo, target, o)
    sol, idx = _solve(lo, target, o, plan)
    m, t, k, sp = sol[idx[start]]
    return float(m), float(t), float(k), float(sp)


def sf_run(level: int, start: int, target: int, o: SFOptions, rng: random.Random,
           limit: int = 2_000_000, plan: Plan | None = None) -> dict:
    plan = plan if plan is not None else sf_plan(level, min(start, 12), target, o)
    star, meso, tries, destroys, spares = start, 0.0, 0, 0, 0
    while star < target and tries < limit:
        (p, d, c), rec, _ = plan[star]
        meso += c
        tries += 1
        r = rng.random()
        if r < p:
            star += 1
        elif r < p + d:
            destroys += 1
            star, used, rmeso = rec
            spares += used
            meso += used * o.spare_price + rmeso
    return {"meso": meso, "tries": tries, "destroys": destroys, "spares": spares,
            "done": star >= target}


def sf_samples(level: int, start: int, target: int, o: SFOptions, n: int = 4000,
               max_steps: int = 300_000, seed: int | None = None,
               plan: Plan | None = None) -> np.ndarray | None:
    """Mesos of n runs, vectorised. None if some runs would not finish in max_steps."""
    plan = plan if plan is not None else sf_plan(level, min(start, 12), target, o)
    rng = np.random.default_rng(seed)
    lo = min(start, 12)
    span = target - lo
    p = np.zeros(span); d = np.zeros(span); c = np.zeros(span); back = np.zeros(span, dtype=int)
    boom_cost = np.zeros(span)
    for s in range(lo, target):
        (p[s - lo], d[s - lo], c[s - lo]), rec, _ = plan[s]
        b, used, rmeso = rec or (s, 0, 0.0)
        back[s - lo] = b - lo
        boom_cost[s - lo] = used * o.spare_price + rmeso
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
        meso[active] += np.where(boom, boom_cost[st], 0.0)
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
    opts = [x for x, on in (("파괴방지 항상", o.prevent is True), ("파괴방지 안 함", o.prevent is False),
                            ("샤이닝", o.shining),
                            ("파괴30%감소", o.destroy_down and not o.shining),
                            (f"MVP {o.mvp}", bool(o.mvp)), ("12성 복구", o.recovery == "12성"),
                            ("흔적 복구", o.recovery == "흔적"),
                            (f"노작 {fmt_meso(o.spare_price)}", o.spare_price > 0)) if on]
    return f"{level}제 {start}→{target}성" + (f" ({', '.join(opts)})" if opts else "")


def starforce_report(level: int, start: int, target: int, o: SFOptions | None = None,
                     one_run: bool = False, seed: int | None = None) -> str:
    o = o or SFOptions()
    top = max_stars(level)
    if not 0 <= start < target:
        return "목표 성이 현재 성보다 커야 해요. 예: !스타포스 250제 17 22"
    if target > top:
        return f"{level}제 장비는 최대 {top}성까지예요."
    plan = sf_plan(level, min(start, 12), target, o)
    mean, tries, booms, spares = sf_expected(level, start, target, o, plan)
    # Percentiles need every sampled run to finish; skip them for huge goals (22→30).
    samples = (sf_samples(level, start, target, o, seed=seed, plan=plan)
               if tries <= 20_000 else None)
    head = f"[스타포스] {_sf_label(level, start, target, o)}"
    if booms <= 0.001:
        spare_note = ""
    else:
        spare_note = ("노작값 포함" if o.spare_price > 0 else "노작값 0으로 계산(노작3억처럼 추가)")
        spare_note += ", 복구 메소는 starforce.site 표 기준"
    lines = [head]
    if one_run:
        run = sf_run(level, start, target, o, random.Random(seed), plan=plan)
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
        if booms > 0.001:
            spare_line = f"노작 평균 {spares:,.2f}개" if spares < 100 else f"노작 평균 {spares:,.0f}개"
            if o.spare_price > 0:
                spare_line += f" ({fmt_meso(spares * o.spare_price)} 포함)"
            lines.append(spare_line)
        luck = _luck_line(samples)
        if luck:
            lines.append(luck)
    lines.extend(_plan_lines(plan, start))
    if spare_note:
        lines.append(f"※ {spare_note}")
    return "\n".join(lines)


def _star_ranges(stars: list[int]) -> str:
    """[15, 16, 17, 19] -> '15~17, 19성'"""
    parts, run = [], []
    for x in sorted(stars):
        if run and x == run[-1] + 1:
            run.append(x)
        else:
            if run:
                parts.append(run)
            run = [x]
    if run:
        parts.append(run)
    return ", ".join(f"{r[0]}" if len(r) == 1 else f"{r[0]}~{r[-1]}" for r in parts) + "성"


def _plan_lines(plan: Plan, start: int) -> list[str]:
    """How the cheapest plan plays: where to use prevention and how to recover."""
    reach, todo = set(), [start]
    while todo:    # stars this plan can actually visit from `start`
        s = todo.pop()
        if s in reach or s not in plan:
            continue
        reach.add(s)
        todo.append(s + 1)
        if plan[s][1]:
            todo.append(plan[s][1][0])
    lines = []
    prevented = [s for s in reach if plan[s][2] and s in PREVENT_STARS and s >= start]
    if prevented:
        lines.append(f"파괴방지: {_star_ranges(prevented)}에서 사용")
    full = [s for s in reach if plan[s][1] and plan[s][1][0] != 12]
    basic = [s for s in reach if plan[s][1] and plan[s][1][0] == 12]
    parts = []
    if full:
        parts.append(f"{_star_ranges(full)} 흔적 복구")
    if basic:
        parts.append(f"{_star_ranges(basic)} 12성 복구")
    if parts:
        lines.append("파괴 시: " + ", ".join(parts))
    return lines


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


def parse_meso(text: str) -> float | None:
    """'3억', '5000만', '1억5000만', '2.5억', '300000000' -> mesos."""
    t = text.replace(",", "").replace(" ", "")
    if t.isdigit():
        return float(t)
    m = re.match(r"^(?:(\d+(?:\.\d+)?)조)?(?:(\d+(?:\.\d+)?)억)?(?:(\d+(?:\.\d+)?)만)?$", t)
    if not m or not any(m.groups()):
        return None
    jo, eok, man = (float(x) if x else 0.0 for x in m.groups())
    return jo * 1e12 + eok * 1e8 + man * 1e4


def _sf_command(args: list[str]) -> str:
    usage = ("사용법: !스타포스 [장비레벨] [현재성] [목표성] (돌려)\n"
             "예: !스타포스 250제 17 22 / !스타포스 200 0 22 파방 샤이닝 돌려\n"
             "기본은 가장 싼 방법(파괴방지, 복구 방식 자동 선택)으로 계산해요.\n"
             "옵션: 샤이닝, 파괴감소, MVP골드, 노작3억(복구용 장비값), 파방/파방안함, 12성복구/흔적복구")
    nums = []
    o = SFOptions()
    one_run = False
    merged: list[str] = []
    for a in args:    # '노작 3억' typed with a space -> '노작3억'
        if merged and merged[-1] in ("노작", "MVP", "mvp"):
            merged[-1] += a
        else:
            merged.append(a)
    for a in merged:
        m = re.match(r"^(\d+)(제|성|레벨)?$", a)
        if m:
            nums.append(int(m.group(1)))
        elif a in ("돌려", "돌리기", "한판", "시뮬"):
            one_run = True
        elif a in ("파방", "파괴방지"):
            o.prevent = True
        elif a in ("파방안함", "노파방"):
            o.prevent = False
        elif a in ("샤이닝", "샤타포스", "샤타", "샤이닝스타포스", "이벤트"):
            o.shining = True
        elif a in ("파괴감소", "파감", "썬데이"):
            o.destroy_down = True
        elif a in ("12성복구", "기본복구"):
            o.recovery = "12성"
        elif a in ("흔적복구", "완전복구", "확정복구"):
            o.recovery = "흔적"
        elif a.upper().startswith("MVP"):
            o.mvp = a[3:]
        elif a.startswith("노작"):
            price = parse_meso(a[2:])
            if price is None:
                return "노작값은 '노작3억', '노작 5000만'처럼 적어 주세요.\n" + usage
            o.spare_price = price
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
