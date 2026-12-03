"""Lotto 6/45 numbers and odds, answered by code (no LLM).

On 2026-12-02 the LLM picked "56" for a 6/45 ticket and called the jackpot odds
1 in 170 million (it is 1 in 8,145,060). Numbers and odds come from here now.
Winning numbers of past draws are not fetched: dhlottery's public JSON API was
removed in its site renewal, so the LLM answers those with a search tool.
"""

from __future__ import annotations

import random
from math import comb

LOTTO_COMMANDS = ("!로또", "!로또번호")
MAX_SETS = 5
TOTAL = comb(45, 6)  # 8,145,060


def rank_ways() -> list[tuple[int, int, str]]:
    """(rank, winning combinations out of TOTAL, rule). The bonus is drawn from
    the 39 numbers left, so a ticket's 6th number can match it (2nd) or one of
    the other 38 (3rd)."""
    return [
        (1, 1, "6개 모두"),
        (2, comb(6, 5), "5개 + 보너스"),
        (3, comb(6, 5) * 38, "5개"),
        (4, comb(6, 4) * comb(39, 2), "4개"),
        (5, comb(6, 3) * comb(39, 3), "3개"),
    ]


def pick_sets(n: int = 1, rng: random.Random | None = None) -> list[list[int]]:
    rng = rng or random.Random()
    n = max(1, min(MAX_SETS, n))
    return [sorted(rng.sample(range(1, 46), 6)) for _ in range(n)]


def odds_text() -> str:
    lines = ["[로또 6/45 당첨 확률] (한 게임 기준)"]
    for rank, ways, rule in rank_ways():
        lines.append(f"{rank}등 ({rule}): {ways:,} / {TOTAL:,} = 약 {TOTAL / ways:,.0f}분의 1")
    return "\n".join(lines)


def picks_text(n: int = 1, rng: random.Random | None = None) -> str:
    sets = pick_sets(n, rng)
    lines = ["[로또 번호] 무작위로 뽑았어 (1~45 중 6개)"]
    for i, s in enumerate(sets):
        label = f"{chr(65 + i)}: " if len(sets) > 1 else ""
        lines.append(label + " ".join(f"{x:02d}" for x in s))
    lines.append(f"1등 확률은 한 게임에 {TOTAL:,}분의 1이야. 재미로만!")
    return "\n".join(lines)


def handle_lotto_command(args: list[str], rng: random.Random | None = None) -> str:
    text = " ".join(args)
    if "확률" in text:
        return odds_text()
    n = 1
    for a in args:
        digits = "".join(ch for ch in a if ch.isdigit())
        if digits:
            n = int(digits)
            break
    return picks_text(n, rng)
