#!/usr/bin/env bash
# Daily backup of everything the bot cannot rebuild, run by kakao-bot-backup.timer.
#
# One archive per day in $BACKUPS/daily (last $KEEP_DAYS kept):
#   - every SQLite DB in data/ (online copy through the SQLite backup API)
#   - chroma_db/ (per-user facts and summaries; its sqlite file copied the same way)
#   - Postgres chat history (pg_dump of the postgres_db container), when it is running
#   - .env WITHOUT MAPLE_KEY_SECRET: the archive must not hold both the encrypted
#     Nexon keys and the key that decrypts them. Keep that secret in a password
#     manager; restoring needs it put back into .env by hand.
#
# Off-site copy (optional): set in .env
#   BACKUP_RCLONE_REMOTE=r2:onban-backup     # any rclone remote:path
#   BACKUP_PASSPHRASE=<long random string>   # the archive is encrypted before upload
# The archive holds API keys, so it is never uploaded unencrypted.
set -uo pipefail
umask 077   # archives and copies are readable by the owner only

REPO="${REPO:-$HOME/workspace/kakao-talk-ai-bot}"
BACKUPS="${BACKUPS:-$HOME/bot-backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"
export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"

cd "$REPO" || exit 1
env_value() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'; }
notify() {
  env ANONYMIZED_TELEMETRY=false PYTHONPATH=. .venv/bin/python scripts/deploy_notify.py "$1" >/dev/null 2>&1 || true
}
fail() { echo "[backup] $1"; notify "[백업 실패] $1"; exit 1; }

TS=$(date +%Y%m%d-%H%M)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/data" "$WORK/chroma_db" "$BACKUPS/daily"
chmod 700 "$BACKUPS" "$BACKUPS/daily"

# SQLite files: online backup so a write in progress cannot corrupt the copy.
.venv/bin/python - "$WORK" <<'PY' || fail "SQLite 복사 실패"
import shutil, sqlite3, sys
from pathlib import Path
out = Path(sys.argv[1])
def copy_db(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as s, sqlite3.connect(dst) as d:
        s.backup(d)
for db in Path("data").glob("*.db"):
    copy_db(db, out / "data" / db.name)
chroma = Path("chroma_db")
if chroma.is_dir():
    for p in chroma.rglob("*"):
        if p.is_file():
            target = out / p
            target.parent.mkdir(parents=True, exist_ok=True)
            copy_db(p, target) if p.suffix == ".sqlite3" else shutil.copy2(p, target)
PY

if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx postgres_db; then
  PGUSER=$(env_value POSTGRES_USER); PGUSER=${PGUSER:-sang}
  docker exec postgres_db pg_dump -U "$PGUSER" chat_db 2>/dev/null | gzip > "$WORK/chat_db.sql.gz" \
    || fail "Postgres 덤프 실패"
fi
grep -v "^MAPLE_KEY_SECRET=" .env > "$WORK/env"
git rev-parse HEAD > "$WORK/HEAD" 2>/dev/null

ARCHIVE="$BACKUPS/daily/bot-$TS.tar.gz"
tar -C "$WORK" -czf "$ARCHIVE" . || fail "압축 실패"
chmod 600 "$ARCHIVE"
ls -1t "$BACKUPS"/daily/bot-*.tar.gz 2>/dev/null | tail -n +$((KEEP_DAYS + 1)) | xargs -r rm -f
SIZE=$(du -h "$ARCHIVE" | cut -f1)
echo "[backup] wrote $ARCHIVE ($SIZE)"

REMOTE=$(env_value BACKUP_RCLONE_REMOTE)
PASS=$(env_value BACKUP_PASSPHRASE)
if [ -n "$REMOTE" ]; then
  command -v rclone >/dev/null || fail "BACKUP_RCLONE_REMOTE가 있는데 rclone이 없어요"
  [ -n "$PASS" ] || fail "BACKUP_PASSPHRASE 없이 외부로 올리지 않아요"
  ENC="$WORK/bot-$TS.tar.gz.enc"
  BACKUP_PASSPHRASE="$PASS" openssl enc -aes-256-cbc -pbkdf2 -salt -pass env:BACKUP_PASSPHRASE \
    -in "$ARCHIVE" -out "$ENC" || fail "암호화 실패"
  rclone copy "$ENC" "$REMOTE" || fail "외부 저장소 업로드 실패 ($REMOTE)"
  rclone delete "$REMOTE" --min-age "${KEEP_DAYS}d" 2>/dev/null || true
  echo "[backup] uploaded to $REMOTE"
fi
