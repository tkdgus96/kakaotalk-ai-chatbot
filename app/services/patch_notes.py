"""Announce bot updates to rooms that asked for it (`!패치노트 켜기`).

After a deploy the bot restarts. Once it has run for SETTLE_SECONDS without
another restart (several pushes in a row become one note), the watcher reads the
commits between the last announced commit and HEAD, asks the light model to keep
only the changes members will notice, and posts the result to opted-in rooms and
to the website notices (category 업데이트). Commits with "[no patch note]" in the
message are left out. Nothing is posted when no change is user-facing.

The first run only records HEAD, so installing this does not announce history.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import time
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage

from app.boss.db import get_conn
from app.boss.utils.week import now_kst
from app.config import settings
from app.dependencies import fact_extractor_llm, logger
from app.services.room_features import is_enabled, post_to_room, rooms_with, set_feature

PATCH_NOTES = "patch_notes"
SETTLE_SECONDS = 30 * 60
QUIET_HOURS = (22, 10)  # hold announcements from 22:00 to 10:00 KST
MAX_COMMITS = 40
SKIP_MARK = "[no patch note]"
SITE_URL = "https://onbanbot.com/notices"

REPO_DIR = Path(__file__).resolve().parents[2]
_STARTED = time.monotonic()

_SYS = (
    "너는 카카오톡 단톡방 봇 '온반봇'의 패치노트를 쓴다. 아래는 개발자가 쓴 커밋 메시지다. "
    "단톡방 멤버가 직접 느끼는 변화만 골라라: 새 명령어나 기능, 답변이 달라진 점, 고쳐진 오류. "
    "내부 구조 변경, 테스트, 문서, 배포·서버 설정, 로그, 성능 측정, 코드 정리는 모두 빼라. "
    "항목마다 한 문장, 해요체, 쓰는 방법이 있으면 명령어 예시를 넣어라(예: !요약). "
    "커밋에 없는 내용은 지어내지 마라. 비슷한 커밋은 한 항목으로 합쳐라. 최대 6개. "
    '반드시 JSON 한 개만 출력: {"title": "20자 이내 제목", "items": ["...", "..."]}. '
    '멤버가 느낄 변화가 없으면 {"title": "", "items": []}.'
)


# --------------------------------------------------------------------- state

def _ensure_table() -> None:
    with get_conn() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS patch_note_state (key TEXT PRIMARY KEY, value TEXT)")


def get_state(key: str) -> str | None:
    _ensure_table()
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM patch_note_state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_state(key: str, value: str) -> None:
    _ensure_table()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO patch_note_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


# ----------------------------------------------------------------------- git

def _git(*args: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", *args], cwd=REPO_DIR, capture_output=True, text=True, timeout=20, check=True
        )
        return out.stdout
    except Exception:
        return None


def head_sha() -> str | None:
    out = _git("rev-parse", "HEAD")
    return out.strip() if out else None


def commits_between(old: str, new: str) -> list[dict] | None:
    """Commits in old..new, oldest first. None if old is not an ancestor of new."""
    if _git("merge-base", "--is-ancestor", old, new) is None:
        return None
    out = _git("log", "--reverse", f"--max-count={MAX_COMMITS}", "--format=%h%x1f%s%x1f%b%x1e", f"{old}..{new}")
    if out is None:
        return None
    commits = []
    for rec in out.split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) < 3 or not parts[0].strip():
            continue
        sha, subject, body = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if SKIP_MARK in subject or SKIP_MARK in body:
            continue
        commits.append({"sha": sha, "subject": subject, "body": body})
    return commits


# ----------------------------------------------------------------------- note

def _parse_note(text: str) -> dict:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return {"title": "", "items": []}
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return {"title": "", "items": []}
    items = [str(i).strip() for i in data.get("items") or [] if str(i).strip()]
    return {"title": str(data.get("title") or "").strip()[:40], "items": items[:6]}


async def write_note(commits: list[dict]) -> dict:
    log = "\n\n".join(f"- {c['subject']}\n{c['body']}".strip() for c in commits)
    resp = await fact_extractor_llm.ainvoke([SystemMessage(content=_SYS), HumanMessage(content=log[:12000])])
    try:
        from app.services.usage_service import record_message_usage

        record_message_usage(resp, "patch_note", settings.light_model, 0)
    except Exception:
        pass
    return _parse_note(resp.content if isinstance(resp.content, str) else str(resp.content))


def format_message(note: dict) -> str:
    title = note["title"] or "업데이트"
    lines = "\n".join(f"• {i}" for i in note["items"])
    return f"[온반봇 업데이트] {title}\n{lines}\n\n지난 공지: {SITE_URL}"


def _quiet(hour: int) -> bool:
    start, end = QUIET_HOURS
    return hour >= start or hour < end


async def maybe_announce(now=None, started: float | None = None) -> bool:
    """Called by the feature watcher. Returns True when a note was posted."""
    now = now or now_kst()
    head = await asyncio.to_thread(head_sha)
    if not head:
        return False
    last = await asyncio.to_thread(get_state, "last_sha")
    if not last:
        await asyncio.to_thread(set_state, "last_sha", head)
        return False
    if last == head:
        return False
    # Wait until this version has been up for a while and it is daytime.
    if time.monotonic() - (_STARTED if started is None else started) < SETTLE_SECONDS or _quiet(now.hour):
        return False

    commits = await asyncio.to_thread(commits_between, last, head)
    # Mark first so a failure below never announces the same range twice.
    await asyncio.to_thread(set_state, "last_sha", head)
    if not commits:
        return False
    note = await write_note(commits)
    if not note["items"]:
        logger.info("patch note: %d commits, nothing user-facing", len(commits))
        return False

    from app.services.site import add_notice

    body = "\n".join(f"• {i}" for i in note["items"])
    await asyncio.to_thread(add_notice, "업데이트", note["title"] or "업데이트", body)
    message = format_message(note)
    for room_id in await asyncio.to_thread(rooms_with, PATCH_NOTES):
        await asyncio.to_thread(post_to_room, room_id, message, f"patch:{head[:12]}:{room_id}")
    logger.info("patch note posted for %s..%s (%d items)", last[:7], head[:7], len(note["items"]))
    return True


# ------------------------------------------------------------------- command

def handle_patch_command(room_id: int, name: str, args: list[str]) -> str | None:
    if name != "!패치노트":
        return None
    arg = args[0] if args else ""
    if arg in ("켜기", "켜", "on"):
        set_feature(room_id, PATCH_NOTES, True)
        return "패치노트 알림을 켰어요. 봇이 업데이트되면 바뀐 점을 정리해서 이 방에 올릴게요."
    if arg in ("끄기", "꺼", "off"):
        set_feature(room_id, PATCH_NOTES, False)
        return "패치노트 알림을 껐어요."
    from app.services.site import list_notices

    latest = list_notices("업데이트", limit=1)
    state = "켜짐" if is_enabled(room_id, PATCH_NOTES) else "꺼짐"
    head = f"패치노트 알림: {state} (!패치노트 켜기 / !패치노트 끄기)"
    if not latest:
        return head
    n = latest[0]
    return f"{head}\n\n[최근 업데이트] {n['title']} ({n['created_at'][:10]})\n{n['body']}"
