"""Tally KakaoTalk mini-game results (오늘의 단어 / 오늘의 챌린지) per member.

Those games post a fixed line under the member's name on completion:
"오늘의 단어 맞히기 성공!" / "오늘의 단어 맞히기 실패!" / "오늘의 챌린지 성공!" (등).
We count success/fail from the raw chat log (FTS) to produce per-member
plays / wins / win-rate leaderboards — a group-native stat no general
chatbot can do. (KakaoTalk doesn't post per-game attempt counts, so a "play"
= one success or fail message that day.)

Members rename themselves daily, so results are credited per user id through
room_stats.Resolver (same rule as the chat statistics) and shown under the
member's latest nickname.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from app.boss.utils.week import now_kst
from app.chat_log import _ensure_fts_available
from app.services import room_stats

GAME_COMMANDS = {"!기록", "!단어기록", "!챌린지기록", "!게임기록", "!랭킹", "!내기록"}

# game_key -> (success substring, fail substring)
_GAMES = {
    "단어": ("오늘의 단어 맞히기 성공", "오늘의 단어 맞히기 실패"),
    "챌린지": ("오늘의 챌린지 성공", "오늘의 챌린지 실패"),
}


def _since(since_days: int | None) -> datetime:
    if not since_days:
        return datetime(2000, 1, 1, tzinfo=now_kst().tzinfo)
    return now_kst() - timedelta(days=since_days)


def stats(room_id: int, game_key: str, since_days: int | None = None) -> list[dict]:
    """Per-member [{key, sender, wins, plays, rate}] sorted by wins then rate."""
    if not _ensure_fts_available():
        return []
    success_sub, fail_sub = _GAMES[game_key]
    res = room_stats.load_resolver(room_id)
    start, end = _since(since_days), now_kst() + timedelta(days=1)
    wins = Counter(m.key for m in room_stats.messages(room_id, start, end, res, like=success_sub))
    fails = Counter(m.key for m in room_stats.messages(room_id, start, end, res, like=fail_sub))
    out = []
    for key in set(wins) | set(fails):
        w = wins.get(key, 0)
        plays = w + fails.get(key, 0)
        out.append({"key": key, "sender": res.name(key), "wins": w, "plays": plays,
                    "rate": (w / plays) if plays else 0.0})
    out.sort(key=lambda d: (d["wins"], d["rate"]), reverse=True)
    return out


def _format_board(title: str, rows: list[dict]) -> str:
    if not rows:
        return f"[{title}]\n아직 기록이 없어."
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"[{title}]"]
    for i, r in enumerate(rows[:10]):
        mark = medals[i] if i < 3 else f"{i + 1}."
        lines.append(
            f"{mark} {r['sender']} — {r['wins']}승/{r['plays']}판 (승률 {round(r['rate'] * 100)}%)"
        )
    return "\n".join(lines)


def _parse_period(args: list[str]) -> tuple[int | None, str]:
    text = " ".join(args)
    if "주" in text or "week" in text.lower():
        return 7, "최근 7일"
    if "월" in text or "month" in text.lower():
        return 30, "최근 30일"
    if "오늘" in text:
        return 1, "오늘"
    return None, "전체"


def _my_line(room_id: int, key: str, game_key: str, game_label: str, since, period_label) -> str:
    for r in stats(room_id, game_key, since):
        if r["key"] == key:
            return f"{game_label}: {r['wins']}승/{r['plays']}판 (승률 {round(r['rate'] * 100)}%)"
    return f"{game_label}: 기록 없음"


def handle_game_command(room_id: int, sender: str, name: str, args: list[str],
                        user_id: int | None = None) -> str | None:
    if name not in GAME_COMMANDS:
        return None
    since, label = _parse_period(args)
    if name == "!내기록":
        key = room_stats.user_key(user_id, sender)
        word = _my_line(room_id, key, "단어", "오늘의 단어", since, label)
        chal = _my_line(room_id, key, "챌린지", "오늘의 챌린지", since, label)
        return f"[{sender} 게임 기록 ({label})]\n{word}\n{chal}"
    if name == "!단어기록":
        return _format_board(f"오늘의 단어 랭킹 ({label})", stats(room_id, "단어", since))
    if name == "!챌린지기록":
        return _format_board(f"오늘의 챌린지 랭킹 ({label})", stats(room_id, "챌린지", since))
    if name in ("!기록", "!게임기록", "!랭킹"):
        word = _format_board(f"오늘의 단어 랭킹 ({label})", stats(room_id, "단어", since))
        chal = _format_board(f"오늘의 챌린지 랭킹 ({label})", stats(room_id, "챌린지", since))
        return word + "\n\n" + chal
    return None
