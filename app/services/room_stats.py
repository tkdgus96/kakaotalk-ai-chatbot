"""Chat statistics for a room, counted from the raw chat log (no LLM).

Members of the main room keep their weight in the nickname, rename daily and
reuse each other's old nicknames, so every count here goes through
`Resolver`: a message is credited to the user id that wore that nickname at
that moment (user_alias first_seen..last_seen) and shown under that user's
latest nickname. Messages from the bot account (by name or by its Iris user
id) are never counted. Senders without an alias row are counted by nickname.

Used by `!방통계`, `!내통계`, `!방리포트` (weekly post), the mini-game boards
and the LLM tool `chat_stats`.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.boss.db import get_conn
from app.boss.utils.week import now_kst
from app.config import settings

WEEKLY_REPORT = "weekly_room_report"
REPORT_WEEKDAY, REPORT_HOUR = 0, 10   # Monday 10:00 KST
STATS_COMMANDS = {"!방통계", "!내통계", "!방리포트"}
_WEEKDAYS = "월화수목금토일"
_URL = re.compile(r"https?://\S+")
_WORD = re.compile(r"[가-힣]{2,}|[A-Za-z]{3,}")
_STOPWORDS = set("""
그리고 그래서 그러면 그런데 근데 그냥 진짜 정말 너무 완전 아니 아님 이제 지금 오늘 내일 어제 우리 다들 요즘
이거 저거 그거 이건 저건 그건 여기 거기 저기 이런 저런 그런 이렇게 저렇게 그렇게 뭔가 무슨 어떻게 어디 언제 누가
했어 했는데 하는 하고 해서 해도 하면 했다 한다 하자 있어 있는 없어 없는 있음 없음 같아 같은 같이 좀더 그래 맞아 맞음
ㅇㅇ 응응 아니야 근데요 일단 계속 다시 많이 조금 하나 하나도 정도 때문 때문에 생각 사람 진심 아마 혹시 나도 너도 나는
너는 내가 니가 제가 저는 이게 그게 저게 뭐야 뭐임 왜케 해야 하네 하냐 해요 있네 없네 되는 되면 됐어 안돼 그거임 아냐
그럼 그럼요 보고 아직 시에 하는데 했네 오케이 이따 나중 먼저 이번 다음 저번 한번 그거야 그치 그니까 아무튼 근데이제
진짜로 어차피 이미 벌써 항상 원래 대충 거의 제일 가장 바로 잠깐 잠시 다른 모든 모두 각자 서로 혼자 같이 다시
샵검색 사진 이모티콘 동영상 사진을 보냈습니다
the and you for that this with are was have
""".split())
# Messages that are only a media marker, kept as text by older bridges.
_MEDIA_ONLY = {"사진", "photo", "이모티콘", "동영상", "샵검색"}


@dataclass
class Message:
    key: str          # "id:<user_id>" or "name:<nickname>"
    created_at: str
    content: str


@dataclass
class Resolver:
    by_sender: dict[str, list] = field(default_factory=dict)
    latest: dict[int, tuple[str, str]] = field(default_factory=dict)
    bot_user_id: int | None = None

    def key(self, sender: str, created_at: str) -> str | None:
        """Who sent it, or None for the bot."""
        if not sender or sender in _bot_names():
            return None
        cands = self.by_sender.get(sender) or []
        if not cands:
            return f"name:{sender}"
        at = (created_at or "")[:19]
        row = next((c for c in cands if c["first_seen"][:19] <= at <= c["last_seen"][:19]), None)
        row = row or max(cands, key=lambda c: c["last_seen"])
        if self.bot_user_id is not None and row["user_id"] == self.bot_user_id:
            return None
        return f"id:{row['user_id']}"

    def name(self, key: str) -> str:
        kind, _, val = key.partition(":")
        if kind == "id" and int(val) in self.latest:
            return self.latest[int(val)][1]
        return val


def _bot_names() -> set[str]:
    # The bot account appears as "Iris" (the bridge) in the log.
    return set(settings.iris_self_names) | {"온반봇", "Iris"}


def load_resolver(room_id: int, bot_user_id: int | None = None) -> Resolver:
    r = Resolver(bot_user_id=bot_user_id)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT user_id, sender, first_seen, last_seen FROM user_alias WHERE room_id=?", (room_id,)
        ).fetchall()
    for a in rows:
        r.by_sender.setdefault(a["sender"], []).append(a)
        if a["user_id"] not in r.latest or a["last_seen"] > r.latest[a["user_id"]][0]:
            r.latest[a["user_id"]] = (a["last_seen"], a["sender"])
    return r


def user_key(user_id: int | None, sender: str) -> str:
    return f"id:{user_id}" if user_id else f"name:{sender}"


def _iso(dt: datetime) -> str:
    return dt.replace(tzinfo=None).isoformat()


def messages(room_id: int, start: datetime, end: datetime, resolver: Resolver,
             like: str | None = None) -> list[Message]:
    sql = "SELECT sender, created_at, content FROM chat_log_fts WHERE room_id=? AND created_at >= ? AND created_at < ?"
    params: list = [str(room_id), _iso(start), _iso(end)]
    if like:
        sql += " AND content LIKE ?"
        params.append(f"%{like}%")
    try:
        with get_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
    except Exception:
        return []
    out = []
    for row in rows:
        key = resolver.key(row["sender"], row["created_at"])
        if key:
            out.append(Message(key, row["created_at"] or "", row["content"] or ""))
    return out


# ----------------------------------------------------------------- periods

def window(period: str, default: str = "오늘") -> tuple[str, datetime, datetime]:
    """'오늘', '어제', '그제', '지난주', '이번주', '이번달', '일주일', '한달', 'N일', '전체'.
    An empty period means `default`; anything unrecognised means today."""
    text = ((period or "").strip() or default).replace(" ", "")
    today = now_kst().replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = today + timedelta(days=1)
    if "전체" in text:
        return "전체", datetime(2000, 1, 1, tzinfo=today.tzinfo), tomorrow
    if "어제" in text:
        return "어제", today - timedelta(days=1), today
    if "그제" in text:
        return "그제", today - timedelta(days=2), today - timedelta(days=1)
    if "지난주" in text:
        start = today - timedelta(days=today.weekday() + 7)
        return "지난주", start, start + timedelta(days=7)
    if "이번주" in text:
        return "이번 주", today - timedelta(days=today.weekday()), tomorrow
    if "이번달" in text:
        return "이번 달", today.replace(day=1), tomorrow
    if "한달" in text:
        return "최근 30일", today - timedelta(days=29), tomorrow
    if "일주일" in text or text in ("주", "주간"):
        return "최근 7일", today - timedelta(days=6), tomorrow
    m = re.search(r"(\d+)일", text)
    if m:
        days = max(1, min(int(m.group(1)), 365))
        return f"최근 {days}일", today - timedelta(days=days - 1), tomorrow
    return "오늘", today, tomorrow


# -------------------------------------------------------------- counting

def _hour_label(h: int) -> str:
    return f"{'오전' if h < 12 else '오후'} {h % 12 or 12}시"


def _is_photo(content: str) -> bool:
    return content.startswith("(사진") or content in ("photo", "사진")


def top_words(msgs: list[Message], n: int = 8, names: set[str] | None = None) -> list[tuple[str, int]]:
    """Most used words, counted once per message. Commands, media markers, game
    result lines, #search shares and member nicknames are left out."""
    skip = {w for name in (names or set()) for w in _WORD.findall(name)}
    c: Counter = Counter()
    for m in msgs:
        text = m.content.strip()
        if (not text or text in _MEDIA_ONLY or text.startswith(("!", "(", "샵검색"))
                or "오늘의 단어" in text or "오늘의 챌린지" in text):
            continue
        for w in set(_WORD.findall(_URL.sub(" ", text))):
            if w not in _STOPWORDS and w.lower() not in _STOPWORDS and w not in skip:
                c[w] += 1
    return c.most_common(n)


def _names(res: Resolver) -> set[str]:
    return set(res.by_sender)


def summarize(msgs: list[Message]) -> dict:
    people = Counter(m.key for m in msgs)
    hours = Counter(int(m.created_at[11:13]) for m in msgs if len(m.created_at) >= 13 and m.created_at[11:13].isdigit())
    days: Counter = Counter()
    for m in msgs:
        try:
            days[datetime.fromisoformat(m.created_at[:19]).weekday()] += 1
        except ValueError:
            pass
    return {
        "total": len(msgs),
        "people": people,
        "hours": hours,
        "days": days,
        "photos": sum(1 for m in msgs if _is_photo(m.content)),
        "links": sum(len(_URL.findall(m.content)) for m in msgs),
    }


def ranked_people(room_id: int, start: datetime, end: datetime, bot_user_id: int | None = None
                  ) -> tuple[list[tuple[str, int]], int, Resolver]:
    res = load_resolver(room_id, bot_user_id)
    s = summarize(messages(room_id, start, end, res))
    return [(res.name(k), n) for k, n in s["people"].most_common()], s["total"], res


# ------------------------------------------------------------- formatting

def format_people(label: str, ranked: list[tuple[str, int]], total: int, top: int = 10) -> str:
    if not total:
        return f"{label} 동안 이 방에 기록된 메시지가 없어요."
    lines = [f"[대화 점유율] {label} · 메시지 {total:,}개 · {len(ranked)}명"]
    for i, (name, n) in enumerate(ranked[:top], 1):
        lines.append(f"{i}. {name} - {n:,}개 ({n / total * 100:.1f}%)")
    rest = ranked[top:]
    if rest:
        n = sum(c for _, c in rest)
        lines.append(f"그 외 {len(rest)}명 - {n:,}개 ({n / total * 100:.1f}%)")
    lines.append("닉네임이 바뀐 사람은 같은 사람으로 합쳐서 가장 최근 닉네임으로 보여줘요. 봇 메시지는 빼고 셌어요.")
    return "\n".join(lines)


def format_room(label: str, s: dict, res: Resolver, words: list[tuple[str, int]], title: str = "방 통계") -> str:
    if not s["total"]:
        return f"{label} 동안 이 방에 기록된 메시지가 없어요."
    total = s["total"]
    lines = [f"[{title}] {label} · 메시지 {total:,}개 · {len(s['people'])}명"]
    top = ", ".join(f"{res.name(k)} {n / total * 100:.0f}%" for k, n in s["people"].most_common(3))
    lines.append(f"▸ 많이 말한 사람: {top}")
    if s["hours"]:
        lines.append("▸ 활발한 시간: " + ", ".join(f"{_hour_label(h)}({n})" for h, n in s["hours"].most_common(3)))
    if len(s["days"]) > 1:
        lines.append("▸ 활발한 요일: " + ", ".join(f"{_WEEKDAYS[d]}({n})" for d, n in s["days"].most_common(3)))
    if words:
        lines.append("▸ 많이 나온 말: " + ", ".join(w for w, _ in words))
    lines.append(f"▸ 사진 {s['photos']}장 · 링크 {s['links']}개")
    return "\n".join(lines)


def format_me(label: str, name: str, key: str, s_room: dict, mine: list[Message],
              names: set[str] | None = None) -> str:
    total = s_room["total"]
    if not mine:
        return f"[{name}님 대화 통계] {label}\n이 기간에 기록된 메시지가 없어요."
    s = summarize(mine)
    order = [k for k, _ in s_room["people"].most_common()]
    rank = order.index(key) + 1 if key in order else None
    lines = [f"[{name}님 대화 통계] {label}",
             f"▸ 메시지 {s['total']:,}개 · 방 전체의 {s['total'] / total * 100:.1f}%"
             + (f" · {len(order)}명 중 {rank}위" if rank else "")]
    if s["hours"]:
        lines.append("▸ 주로 말하는 시간: " + ", ".join(_hour_label(h) for h, _ in s["hours"].most_common(2)))
    words = top_words(mine, 5, names=names)
    if words:
        lines.append("▸ 많이 쓴 말: " + ", ".join(w for w, _ in words))
    lines.append(f"▸ 사진 {s['photos']}장 · 링크 {s['links']}개")
    return "\n".join(lines)


# ------------------------------------------------------------ entry points

def room_text(room_id: int, period: str, bot_user_id: int | None = None) -> str:
    label, start, end = window(period, default="최근 7일")
    res = load_resolver(room_id, bot_user_id)
    msgs = messages(room_id, start, end, res)
    return format_room(label, summarize(msgs), res, top_words(msgs, names=_names(res)))


def people_text(room_id: int, period: str, bot_user_id: int | None = None) -> str:
    label, start, end = window(period)
    ranked, total, _ = ranked_people(room_id, start, end, bot_user_id)
    return format_people(label, ranked, total)


def me_text(room_id: int, user_id: int | None, sender: str, period: str, bot_user_id: int | None = None) -> str:
    label, start, end = window(period, default="최근 7일")
    res = load_resolver(room_id, bot_user_id)
    msgs = messages(room_id, start, end, res)
    key = user_key(user_id, sender)
    name = res.name(key) if key.startswith("id:") else sender
    return format_me(label, name, key, summarize(msgs), [m for m in msgs if m.key == key], _names(res))


def weekly_report(room_id: int, now: datetime, bot_user_id: int | None = None) -> str | None:
    """Last Monday..Sunday, compared with the week before. None if the week was empty."""
    this_monday = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())
    start, prev = this_monday - timedelta(days=7), this_monday - timedelta(days=14)
    res = load_resolver(room_id, bot_user_id)
    msgs = messages(room_id, start, this_monday, res)
    if not msgs:
        return None
    s = summarize(msgs)
    before = len(messages(room_id, prev, start, res))
    label = f"{start:%m/%d}~{(this_monday - timedelta(days=1)):%m/%d}"
    text = format_room(label, s, res, top_words(msgs, names=_names(res)), title="지난주 방 리포트")
    if before:
        change = (s["total"] - before) / before * 100
        text += f"\n▸ 그 전주보다 메시지 {abs(change):.0f}% {'많아요' if change >= 0 else '적어요'} ({before:,}개 → {s['total']:,}개)"
    return text + "\n끄기: !방리포트 끄기"


def handle_stats_command(room_id: int, sender: str, user_id: int | None, name: str, args: list[str],
                         bot_user_id: int | None = None) -> str | None:
    if name not in STATS_COMMANDS:
        return None
    period = " ".join(args)
    if name == "!방통계":
        return room_text(room_id, period, bot_user_id)
    if name == "!내통계":
        return me_text(room_id, user_id, sender, period, bot_user_id)
    from app.services.room_features import is_enabled, set_feature

    arg = args[0] if args else ""
    if arg in ("켜기", "켜", "on"):
        set_feature(room_id, WEEKLY_REPORT, True)
        return "매주 월요일 오전 10시에 지난주 방 리포트(대화량, 많이 말한 사람, 활발한 시간, 많이 나온 말)를 올릴게요."
    if arg in ("끄기", "꺼", "off"):
        set_feature(room_id, WEEKLY_REPORT, False)
        return "주간 방 리포트를 껐어요."
    if arg in ("미리보기", "보기"):
        return weekly_report(room_id, now_kst(), bot_user_id) or "지난주에 기록된 메시지가 없어요."
    state = "켜짐" if is_enabled(room_id, WEEKLY_REPORT) else "꺼짐"
    return f"주간 방 리포트: {state}\n!방리포트 켜기 / 끄기 / 미리보기"


async def post_weekly_reports(now: datetime) -> int:
    """Watcher step: Monday REPORT_HOUR, once per room per week."""
    import asyncio

    from app.services.iris_service import get_bot_user_id
    from app.services.room_features import post_to_room, rooms_with

    rooms = await asyncio.to_thread(rooms_with, WEEKLY_REPORT)
    if not rooms:
        return 0
    try:
        bot_id = await get_bot_user_id()
    except Exception:
        bot_id = None
    sent = 0
    for room_id in rooms:
        text = await asyncio.to_thread(weekly_report, room_id, now, bot_id)
        if text and await asyncio.to_thread(post_to_room, room_id, text, f"weekly-report:{room_id}:{now:%Y-%m-%d}"):
            sent += 1
    return sent
