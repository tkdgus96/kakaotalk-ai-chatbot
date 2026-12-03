"""Meal recommendation context and random choices.

`!저메추`, `!점메추`, `!뭐먹지`, `!ㅁㅁㅈ` were the most used commands in the main
room (Oct~Dec 2026), and the model answered them with the same "국물 요리
어때?" prose every time. The model still makes the pick, but the
recommend_menu tool hands it what to weigh: the meal, the season, today's
weather, what this user got in the last week, and a shortlist from a fixed menu
list filtered by the request ("매운", "국물", "가벼운"...) and weighted by meal
time and season. The member's remembered tastes and constraints reach the model
through the graph's recommendation block. The reply is scanned for menu names
(find_menus) so the next pick skips them.

`!골라 A, B, C` (and the pick_one tool) picks one of the given options by code.
"""

from __future__ import annotations

import random
import re
from datetime import datetime

from app.recommendation import get_recent_recommendations, record_recommendations

PICK_COMMANDS = ("!골라", "!골라줘", "!선택")

# name -> tags. Tags: 국물 매운 고기 면 밥 가벼운 분식 중식 일식 양식 야식 해산물
_MENUS: dict[str, set[str]] = {
    "김치찌개": {"국물", "매운", "밥"}, "된장찌개": {"국물", "밥"}, "부대찌개": {"국물", "매운", "밥"},
    "순두부찌개": {"국물", "매운", "밥"}, "감자탕": {"국물", "고기", "매운"}, "순대국": {"국물", "밥"},
    "돼지국밥": {"국물", "고기", "밥"}, "설렁탕": {"국물", "고기", "밥"}, "갈비탕": {"국물", "고기", "밥"},
    "육개장": {"국물", "매운", "고기"}, "닭볶음탕": {"국물", "매운", "고기"}, "알탕": {"국물", "해산물", "매운"},
    "제육볶음": {"고기", "매운", "밥"}, "불고기": {"고기", "밥"}, "삼겹살": {"고기"},
    "돼지갈비": {"고기"}, "닭갈비": {"고기", "매운"}, "보쌈": {"고기", "야식"}, "족발": {"고기", "야식"},
    "곱창": {"고기", "야식"}, "양꼬치": {"고기", "야식"}, "샤브샤브": {"국물", "고기", "가벼운"},
    "비빔밥": {"밥", "가벼운"}, "김밥": {"분식", "밥", "가벼운"}, "떡볶이": {"분식", "매운"},
    "라볶이": {"분식", "매운", "면"}, "순대": {"분식"}, "돈까스": {"일식", "고기", "밥"},
    "초밥": {"일식", "해산물", "가벼운"}, "회덮밥": {"해산물", "밥", "가벼운"}, "라멘": {"일식", "면", "국물"},
    "우동": {"일식", "면", "국물"}, "소바": {"일식", "면", "가벼운"}, "규동": {"일식", "고기", "밥"},
    "카레": {"일식", "밥"}, "짜장면": {"중식", "면"}, "짬뽕": {"중식", "면", "국물", "매운"},
    "탕수육": {"중식", "고기"}, "마라탕": {"중식", "국물", "매운"}, "마라샹궈": {"중식", "매운"},
    "볶음밥": {"중식", "밥"}, "쌀국수": {"면", "국물", "가벼운"}, "팟타이": {"면"},
    "냉면": {"면", "가벼운"}, "칼국수": {"면", "국물"}, "잔치국수": {"면", "국물", "가벼운"},
    "비빔국수": {"면", "매운", "가벼운"}, "콩국수": {"면", "가벼운"}, "파스타": {"양식", "면"},
    "피자": {"양식", "야식"}, "햄버거": {"양식"}, "샐러드": {"양식", "가벼운"}, "포케": {"가벼운", "해산물"},
    "샌드위치": {"양식", "가벼운"}, "스테이크": {"양식", "고기"}, "치킨": {"고기", "야식"},
    "닭강정": {"고기", "야식"}, "라면": {"면", "국물", "야식", "분식"}, "오므라이스": {"밥"},
    "아구찜": {"해산물", "매운"}, "생선구이": {"해산물", "밥", "가벼운"}, "쭈꾸미볶음": {"해산물", "매운", "밥"},
    "낙곱새": {"해산물", "매운", "밥"}, "닭가슴살 샐러드": {"가벼운"}, "월남쌈": {"가벼운"},
}

# Words in the request -> tag filter.
_WANT = {
    "매운": "매운", "매콤": "매운", "얼큰": "매운", "국물": "국물", "따뜻": "국물", "뜨끈": "국물",
    "비올": "국물", "비 올": "국물", "비오는": "국물", "비 오는": "국물", "추운": "국물", "쌀쌀": "국물",
    "해장": "국물",
    "고기": "고기", "면": "면", "국수": "면", "밥": "밥", "가벼": "가벼운", "건강": "가벼운",
    "다이어트": "가벼운", "깔끔": "가벼운", "분식": "분식", "중식": "중식", "중국": "중식",
    "일식": "일식", "일본": "일식", "양식": "양식", "해산물": "해산물", "회": "해산물", "야식": "야식",
}


def meal_for(now: datetime) -> str:
    h = now.hour
    if 5 <= h < 10:
        return "아침"
    if 10 <= h < 15:
        return "점심"
    if 15 <= h < 21:
        return "저녁"
    return "야식"


def _weight(tags: set[str], meal: str, month: int) -> float:
    w = 1.0
    if month in (11, 12, 1, 2) and "국물" in tags:
        w *= 1.8   # cold months
    if month in (6, 7, 8) and tags & {"가벼운"}:
        w *= 1.5
    if month in (6, 7, 8) and "국물" in tags:
        w *= 0.7
    if meal == "야식":
        w *= 2.5 if "야식" in tags else 0.4
    if meal == "아침":
        w *= 1.6 if tags & {"가벼운", "밥"} else 0.5
    if meal == "점심" and "야식" in tags:
        w *= 0.5
    return w


def shortlist(request: str = "", meal: str = "저녁", recent: list[str] | None = None,
              now: datetime | None = None, rng: random.Random | None = None,
              n: int = 8) -> tuple[list[str], str]:
    """Up to n candidates drawn by weight, without this user's recent picks.
    Returns (candidates, note about the filter)."""
    now = now or datetime.now()
    rng = rng or random.Random()
    wants = {tag for word, tag in _WANT.items() if word in request}
    pool = {name: tags for name, tags in _MENUS.items() if wants <= tags}
    note = ""
    if not pool:
        pool = dict(_MENUS)
        note = "조건에 딱 맞는 메뉴가 목록에 없어서 전체에서 뽑음"
    fresh = {name: tags for name, tags in pool.items() if name not in set(recent or [])} or pool
    names = list(fresh)
    weights = [_weight(fresh[name], meal, now.month) for name in names]
    picked: list[str] = []
    while names and len(picked) < n:
        i = rng.choices(range(len(names)), weights=weights)[0]
        picked.append(names.pop(i))
        weights.pop(i)
    return picked, note


def season_for(now: datetime) -> str:
    return {12: "겨울", 1: "겨울", 2: "겨울", 3: "봄", 4: "봄", 5: "봄",
            6: "여름", 7: "여름", 8: "여름"}.get(now.month, "가을")


def find_menus(text: str) -> list[str]:
    """Menu names from the list that appear in a reply, in order of appearance."""
    hits = [(text.find(name), name) for name in _MENUS if name in text]
    # "치킨" inside "닭가슴살 샐러드"-style overlaps: keep the longer name at a position
    hits.sort(key=lambda x: (x[0], -len(x[1])))
    out: list[str] = []
    for _, name in hits:
        if not any(name in longer for longer in out):
            out.append(name)
    return out


def split_options(text: str) -> list[str]:
    """'자담, 푸라닭, 처갓집 중에' / '돼지고기vs소고기' / '라면 or 밥' -> options."""
    t = text.strip().rstrip("?？!. ")
    t = re.sub(r"\s*(중에|중|에서)\s*(뭐|무엇|하나|어떤|골라).*$", "", t)
    t = re.sub(r"\s*(뭐\s*먹지|뭐를?\s*먹을까|무엇을\s*먹을까|골라\s*줘?)$", "", t)
    parts = re.split(r"\s*(?:,|/|vs\.?|\sor\s|아니면|또는)\s*", t, flags=re.IGNORECASE)
    return [p.strip() for p in parts if p.strip()]


def pick_one_text(options: list[str], rng: random.Random | None = None) -> str:
    rng = rng or random.Random()
    opts = list(dict.fromkeys(o.strip() for o in options if o.strip()))
    if len(opts) < 2:
        return "고를 후보를 두 개 이상 줘. 예: !골라 짜장, 짬뽕, 볶음밥"
    return f"{rng.choice(opts)}! (후보 {len(opts)}개 중에 무작위로 골랐어)"


def handle_pick_command(args: list[str], rng: random.Random | None = None) -> str:
    return pick_one_text(split_options(" ".join(args)), rng)
