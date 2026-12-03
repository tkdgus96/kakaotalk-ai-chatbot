"""Capture user corrections as an accuracy signal.

When a user replies right after a bot answer with "틀렸어 / 아니야 / 이미 나왔는데"
etc., log (correction, prev question, prev answer) to feedback_log. This turns
real-world mistakes into reviewable data (later promoted to eval cases).
"""

from __future__ import annotations

import re

from app.boss.db import get_conn
from app.boss.utils.week import now_kst
from app.config import settings
from app.dependencies import logger

_CORRECTION_MARKERS = (
    "틀렸", "틀림", "틀린", "아니야", "아닌데", "아니잖", "잘못", "거짓",
    "이미 나왔", "이미나왔", "옛날", "구식", "그거 아니", "그게 아니", "말이 안",
    "부정확", "오답", "예전 정보", "낡은",
)


def is_correction(msg: str) -> bool:
    text = re.sub(r"^\[[^\]]+\]:\s*", "", (msg or "").strip())
    return any(m in text for m in _CORRECTION_MARKERS)


def record_correction(room_id: int, sender: str, correction: str,
                      prev_question: str | None, prev_answer: str | None) -> None:
    try:
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO feedback_log (room_id, sender, correction, prev_question, "
                "prev_answer, created_at) VALUES (?,?,?,?,?,?)",
                (room_id, sender, correction[:500],
                 (prev_question or "")[:500], (prev_answer or "")[:1000],
                 now_kst().isoformat()),
            )
        logger.info("feedback logged room_id=%s sender=%s", room_id, sender)
    except Exception as e:
        logger.warning("feedback record failed: %s", e)


def recent_feedback(days: int = 1, limit: int = 10) -> list[dict]:
    from datetime import timedelta

    cutoff = (now_kst() - timedelta(days=days)).isoformat()
    try:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT sender, correction, prev_question, created_at FROM feedback_log "
                "WHERE created_at >= ? ORDER BY id DESC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


# Last LLM answer per room: (monotonic time, question line, answer). In memory on
# purpose: after a restart the next answer starts it again, and a missed
# correction costs nothing.
_LAST_ANSWER: dict[int, tuple[float, str, str]] = {}
# How long after a bot answer a marker word still counts as a correction. Most
# room chatter with "아니야/거짓말" is people talking to each other, so a plain
# message only counts right after the answer; a !message (addressed to the bot)
# or a KakaoTalk reply to the bot gets more room.
PLAIN_WINDOW_S = 120
COMMAND_WINDOW_S = 600


def note_bot_answer(room_id: int, question: str, answer: str) -> None:
    import time

    _LAST_ANSWER[room_id] = (time.monotonic(), question, answer)


def _bot_names() -> set[str]:
    return set(settings.iris_self_names) | {"온반봇", "Iris"}


def maybe_log_correction(room_id: int, sender: str, msg: str, is_command: bool = False,
                         quoted_sender: str | None = None) -> bool:
    """Log msg as a correction when it pushes back on the bot's last answer:
    it has a correction marker, does not come from the bot, and either replies to
    a bot message or follows the bot's answer closely (PLAIN_WINDOW_S, or
    COMMAND_WINDOW_S for a !message). Returns True if logged."""
    import time

    bots = _bot_names()
    if sender in bots or not is_correction(msg):
        return False
    last = _LAST_ANSWER.get(room_id)
    if not last:
        return False
    age = time.monotonic() - last[0]
    replied_to_bot = bool(quoted_sender) and quoted_sender in bots
    window = COMMAND_WINDOW_S if (is_command or replied_to_bot) else PLAIN_WINDOW_S
    if age > window:
        return False
    record_correction(room_id, sender, msg, last[1], last[2])
    return True
