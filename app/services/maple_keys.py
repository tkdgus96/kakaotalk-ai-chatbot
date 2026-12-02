"""Personal Nexon API keys for account-only APIs (scheduler, character list).

Nexon only answers those APIs for the account that owns the key, so each user
registers their own key. The key is never typed into the group chat: `!내보스`
sends a one-time link (10 minutes) to a page where the key is entered, checked
against Nexon, encrypted (Fernet, MAPLE_KEY_SECRET) and tied to the KakaoTalk
user id. Links are only issued when PUBLIC_BASE_URL is https.

Policy (see /privacy): keys are only tied to a KakaoTalk user id, never to a
nickname; a key unused for KEY_RETENTION_DAYS is deleted, and so are link rows
a day after they expire. Backups do not carry MAPLE_KEY_SECRET.

If Nexon opens its OpenID login ("게임 데이터 활용 로그인") to this bot later,
only the page changes: everything after "a key for this user" stays the same.
"""

from __future__ import annotations

import html
import secrets
from datetime import timedelta

from cryptography.fernet import Fernet, InvalidToken

from app.boss.db import get_conn, init_schema
from app.boss.utils.week import now_kst
from app.config import settings
from app.dependencies import logger

LINK_MINUTES = 10
MAX_ATTEMPTS = 5
KEY_RETENTION_DAYS = 90


def user_key(sender_id: int | None) -> str | None:
    """Keys are tied to the stable KakaoTalk user id only. Nicknames change daily
    and can be copied, so without a user id there is no key."""
    return f"id:{sender_id}" if sender_id else None


def _fernet() -> Fernet | None:
    if not settings.maple_key_secret:
        return None
    try:
        return Fernet(settings.maple_key_secret.encode())
    except (ValueError, TypeError):
        logger.warning("MAPLE_KEY_SECRET is not a valid Fernet key")
        return None


def enabled() -> bool:
    return _fernet() is not None


def https_ok() -> bool:
    return settings.public_base_url.startswith("https://") or settings.maple_key_allow_http


# ------------------------------------------------------------------ storage

def get_key(ukey: str) -> str | None:
    f = _fernet()
    if not f:
        return None
    init_schema()
    with get_conn() as conn:
        row = conn.execute("SELECT key_enc FROM maple_api_key WHERE user_key=?", (ukey,)).fetchone()
    if not row:
        return None
    try:
        key = f.decrypt(row["key_enc"].encode()).decode()
    except InvalidToken:
        logger.warning("stored Nexon key could not be decrypted (secret changed?)")
        return None
    with get_conn() as conn:
        conn.execute("UPDATE maple_api_key SET last_used_at=? WHERE user_key=?", (now_kst().isoformat(), ukey))
    return key


def save_key(ukey: str, display_name: str, api_key: str, character_count: int) -> None:
    f = _fernet()
    if not f:
        raise RuntimeError("MAPLE_KEY_SECRET is not set")
    now = now_kst().isoformat()
    init_schema()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO maple_api_key (user_key, display_name, key_enc, character_count, created_at, updated_at,
                                       last_used_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_key) DO UPDATE SET display_name=excluded.display_name, key_enc=excluded.key_enc,
                character_count=excluded.character_count, updated_at=excluded.updated_at,
                last_used_at=excluded.last_used_at
            """,
            (ukey, display_name, f.encrypt(api_key.encode()).decode(), character_count, now, now, now),
        )


def delete_key(ukey: str) -> bool:
    init_schema()
    with get_conn() as conn:
        return conn.execute("DELETE FROM maple_api_key WHERE user_key=?", (ukey,)).rowcount > 0


def purge_stale(now=None) -> tuple[int, int]:
    """Delete keys unused for KEY_RETENTION_DAYS and link rows a day past expiry.
    Returns (keys deleted, links deleted). Run daily by the feature watcher."""
    now = now or now_kst()
    key_cutoff = (now - timedelta(days=KEY_RETENTION_DAYS)).isoformat()
    link_cutoff = (now - timedelta(days=1)).isoformat()
    init_schema()
    with get_conn() as conn:
        keys = conn.execute(
            "DELETE FROM maple_api_key WHERE COALESCE(last_used_at, updated_at) < ?", (key_cutoff,)
        ).rowcount
        links = conn.execute("DELETE FROM maple_key_link WHERE expires_at < ?", (link_cutoff,)).rowcount
    if keys or links:
        logger.info("maple keys purged: %s stale keys, %s old links", keys, links)
    return keys, links


# -------------------------------------------------------------------- links

def issue_link(ukey: str, display_name: str, room_id: int) -> str:
    token = secrets.token_urlsafe(24)
    init_schema()
    with get_conn() as conn:
        # One live link per user: issuing a new one retires the old ones.
        conn.execute("UPDATE maple_key_link SET used_at=? WHERE user_key=? AND used_at IS NULL",
                     (now_kst().isoformat(), ukey))
        conn.execute(
            "INSERT INTO maple_key_link (token, user_key, display_name, room_id, expires_at) VALUES (?, ?, ?, ?, ?)",
            (token, ukey, display_name, room_id, (now_kst() + timedelta(minutes=LINK_MINUTES)).isoformat()),
        )
    return f"{settings.public_base_url.rstrip('/')}/maple/key/{token}"


def load_link(token: str) -> dict | None:
    """The link if it can still be used, else None."""
    init_schema()
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM maple_key_link WHERE token=?", (token,)).fetchone()
    if not row:
        return None
    link = {k: row[k] for k in row.keys()}
    from datetime import datetime

    if link["used_at"] or datetime.fromisoformat(link["expires_at"]) < now_kst() or link["attempts"] >= MAX_ATTEMPTS:
        return None
    return link


def _count_attempt(token: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE maple_key_link SET attempts=attempts+1 WHERE token=?", (token,))


def _mark_used(token: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE maple_key_link SET used_at=? WHERE token=?", (now_kst().isoformat(), token))


async def check_key(api_key: str) -> list[dict] | None:
    """Characters of the key's account, or None if Nexon rejects the key."""
    from app.tools.maplestory import nexon_get

    data = await nexon_get("character/list", api_key=api_key)
    accounts = data.get("account_list")
    if accounts is None:
        return None
    return [c for a in accounts for c in a.get("character_list") or []]


async def register(token: str, api_key: str) -> tuple[bool, str]:
    """Handle the form. Returns (done, message for the page)."""
    link = load_link(token)
    if not link:
        return False, "링크가 만료됐거나 이미 사용됐어요. 카카오톡에서 !내보스 를 다시 입력해 주세요."
    api_key = (api_key or "").strip()
    _count_attempt(token)
    if not api_key or len(api_key) > 200 or any(ch.isspace() for ch in api_key):
        return False, "API Key 형식이 아니에요. 복사한 키를 그대로 붙여넣어 주세요."
    chars = await check_key(api_key)
    if chars is None:
        return False, "넥슨에서 이 키를 확인하지 못했어요. 메이플스토리용으로 발급한 키인지 확인해 주세요."
    save_key(link["user_key"], link["display_name"], api_key, len(chars))
    _mark_used(token)
    top = sorted(chars, key=lambda c: -(c.get("character_level") or 0))[:3]
    names = ", ".join(f"{c.get('character_name')}(Lv.{c.get('character_level')})" for c in top)
    return True, f"등록했어요. 캐릭터 {len(chars)}개를 확인했습니다 ({names} 등). 카카오톡에서 !내보스 를 입력하세요."


# --------------------------------------------------------------------- page

_PAGE = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>넥슨 API 키 등록</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#f5f7fb;margin:0;padding:16px;color:#222}}
.card{{max-width:560px;margin:0 auto;background:#fff;border-radius:12px;padding:20px;box-shadow:0 6px 24px rgba(0,0,0,.08)}}
h1{{font-size:20px;margin:0 0 8px}} .who{{background:#eef4ff;border-radius:8px;padding:10px 12px;margin:12px 0;font-weight:600}}
ol{{padding-left:20px;line-height:1.7}} input{{width:100%;box-sizing:border-box;padding:12px;border:1px solid #ccd;border-radius:8px;font-size:15px}}
button{{width:100%;margin-top:10px;padding:12px;border:0;border-radius:8px;background:#2563eb;color:#fff;font-size:16px}}
.msg{{padding:10px 12px;border-radius:8px;margin:12px 0}} .err{{background:#fdecec;color:#a11}} .ok{{background:#e8f7ee;color:#165c34}}
.muted{{color:#666;font-size:13px;line-height:1.6}} a{{color:#2563eb}}
</style></head><body><div class="card">
<h1>메이플 보스 현황용 API 키 등록</h1>
{body}
</div></body></html>"""

_GUIDE = """<div class="who">{name}님 계정으로 등록됩니다. 본인이 아니면 이 창을 닫아 주세요.</div>
<ol>
<li><a href="https://openapi.nexon.com/ko/my-application/" target="_blank" rel="noopener">넥슨 Open API 내 애플리케이션</a>에 넥슨 계정으로 로그인</li>
<li>애플리케이션 등록: 게임은 <b>메이플스토리</b>, 단계는 <b>개발 단계</b>, 서비스명은 아무거나</li>
<li>발급된 <b>API Key</b>를 복사해서 아래에 붙여넣기</li>
</ol>
{msg}
<form method="post"><input name="api_key" placeholder="API Key 붙여넣기" autocomplete="off" required>
<button type="submit">등록</button></form>
<p class="muted">이 키로는 게임을 조작할 수 없고, 계정의 캐릭터 목록·보스 진행 같은 조회만 됩니다.
키는 암호화해서 저장하며, 카카오톡에서 <b>!내보스 키삭제</b>로 지우거나 넥슨 사이트에서 애플리케이션을 삭제하면 바로 쓸 수 없게 됩니다.
링크는 {minutes}분 동안 한 번만 쓸 수 있어요. 90일 동안 !내보스를 쓰지 않으면 키는 자동으로 지워져요.
자세한 내용은 <a href="https://onbanbot.com/privacy" target="_blank" rel="noopener">개인정보 처리 안내</a>를 확인해 주세요.</p>"""


def render_form(link: dict, error: str = "") -> str:
    msg = f'<div class="msg err">{html.escape(error)}</div>' if error else ""
    return _PAGE.format(body=_GUIDE.format(name=html.escape(link["display_name"]), msg=msg, minutes=LINK_MINUTES))


def render_message(text: str, ok: bool) -> str:
    return _PAGE.format(body=f'<div class="msg {"ok" if ok else "err"}">{html.escape(text)}</div>')
