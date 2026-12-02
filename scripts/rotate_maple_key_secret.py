"""Replace MAPLE_KEY_SECRET and re-encrypt every stored personal Nexon key.

Use it when the secret may have leaked (a backup with the secret, a copied
.env, a shared screen). Run on the server from the repo root:

    .venv/bin/python scripts/rotate_maple_key_secret.py            # check only
    .venv/bin/python scripts/rotate_maple_key_secret.py --apply    # rotate
    npx --no-install pm2 restart kakao-talk-ai-bot --update-env

--apply generates a new Fernet key, re-encrypts all rows of maple_api_key in
one transaction, then writes the new value into .env (the old .env is kept as
.env.before-rotate-<time>, mode 600; delete it once the bot works). The new
secret is never printed: read it with `grep MAPLE_KEY_SECRET .env` in your own
terminal and store it in the password manager, replacing the old one.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


def rotate_rows(conn: sqlite3.Connection, old: Fernet, new: Fernet, apply: bool) -> tuple[int, int]:
    """Re-encrypt maple_api_key. Returns (rows ok, rows that the old secret cannot read).
    Nothing is written when apply is False or when any row fails."""
    rows = conn.execute("SELECT user_key, key_enc FROM maple_api_key").fetchall()
    plain: list[tuple[str, bytes]] = []
    bad = 0
    for user_key, key_enc in rows:
        try:
            plain.append((user_key, old.decrypt(key_enc.encode())))
        except InvalidToken:
            bad += 1
    if apply and not bad:
        with conn:
            for user_key, raw in plain:
                conn.execute("UPDATE maple_api_key SET key_enc=? WHERE user_key=?",
                             (new.encrypt(raw).decode(), user_key))
    return len(plain), bad


def _replace_env_value(env_path: Path, name: str, value: str) -> None:
    lines = env_path.read_text().splitlines()
    out = [f"{name}={value}" if line.startswith(f"{name}=") else line for line in lines]
    if not any(line.startswith(f"{name}=") for line in lines):
        out.append(f"{name}={value}")
    env_path.write_text("\n".join(out) + "\n")
    os.chmod(env_path, 0o600)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="re-encrypt and write the new secret to .env")
    parser.add_argument("--env", default=".env")
    args = parser.parse_args()

    from dotenv import dotenv_values

    env_path = Path(args.env)
    values = dotenv_values(env_path)
    old_secret = values.get("MAPLE_KEY_SECRET") or ""
    if not old_secret:
        print("MAPLE_KEY_SECRET이 .env에 없어요.")
        return 1
    db_url = values.get("BOSS_DB_URL") or "sqlite:///./data/boss_bot.db"
    db_path = db_url.removeprefix("sqlite:///")

    old = Fernet(old_secret.encode())
    new_secret = Fernet.generate_key().decode()
    conn = sqlite3.connect(db_path)
    ok, bad = rotate_rows(conn, old, Fernet(new_secret.encode()), apply=False)
    print(f"저장된 키 {ok + bad}개 중 지금 비밀값으로 풀리는 키 {ok}개, 안 풀리는 키 {bad}개")
    if bad:
        print("안 풀리는 키가 있어서 중단해요. 비밀값이 이미 바뀐 건 아닌지 확인해 주세요.")
        return 1
    if not args.apply:
        print("점검만 했어요. 교체하려면 --apply 를 붙여 다시 실행하세요.")
        return 0

    backup = env_path.with_name(f"{env_path.name}.before-rotate-{datetime.now():%Y%m%d%H%M%S}")
    shutil.copy2(env_path, backup)
    os.chmod(backup, 0o600)
    rotate_rows(conn, old, Fernet(new_secret.encode()), apply=True)
    _replace_env_value(env_path, "MAPLE_KEY_SECRET", new_secret)
    print(f"키 {ok}개를 새 비밀값으로 다시 암호화하고 .env를 바꿨어요 (이전 .env: {backup}).")
    print("1) 봇 재시작: npx --no-install pm2 restart kakao-talk-ai-bot --update-env")
    print("2) 새 값을 비밀번호 관리자에 저장: grep MAPLE_KEY_SECRET .env (직접 터미널에서)")
    print(f"3) !내보스가 되는지 확인한 뒤 {backup} 를 지우세요.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
