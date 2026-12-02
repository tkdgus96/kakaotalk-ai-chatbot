#!/usr/bin/env bash
# Pull-based deploy: run on the server by a systemd timer (every 2 minutes).
#
# Push to origin/main from anywhere; this script notices the new commit, backs up
# the DB and .env, fast-forwards, installs requirements if they changed, runs the
# unit tests, restarts the bot under PM2 and checks /healthz. If tests or the
# health check fail it goes back to the previous commit and restarts that.
# The result is posted to the KakaoTalk self-chat (REPORT_CHAT_ID).
#
# A commit message containing "[skip deploy]" is not deployed.
set -uo pipefail
umask 077   # backups are readable by the owner only

# git reset during a rollback may rewrite this file while bash is still reading it,
# so run from a copy outside the repo.
if [ -z "${AUTO_DEPLOY_COPY:-}" ]; then
  cp "$0" /tmp/kakao-bot-deploy.sh
  AUTO_DEPLOY_COPY=1 exec bash /tmp/kakao-bot-deploy.sh "$@"
fi

REPO="${REPO:-$HOME/workspace/kakao-talk-ai-bot}"
APP="${PM2_APP:-kakao-talk-ai-bot}"
BRANCH="${DEPLOY_BRANCH:-main}"
BACKUPS="${BACKUPS:-$HOME/bot-backups}"
KEEP_BACKUPS=10
export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"

cd "$REPO" || exit 1
exec 9>/tmp/kakao-bot-deploy.lock
flock -n 9 || exit 0  # another run is in progress

log() { echo "[auto-deploy] $*"; }
notify() {
  env ANONYMIZED_TELEMETRY=false PYTHONPATH=. .venv/bin/python scripts/deploy_notify.py "$1" >/dev/null 2>&1 || true
}
pm2() { npx --no-install pm2 "$@"; }
healthy() {
  for _ in $(seq 1 30); do
    sleep 2
    curl -fsS -m 3 http://127.0.0.1:8000/healthz >/dev/null 2>&1 && return 0
  done
  return 1
}

git fetch -q origin "$BRANCH" || { log "fetch failed"; exit 1; }
OLD=$(git rev-parse HEAD)
NEW=$(git rev-parse "origin/$BRANCH")
[ "$OLD" = "$NEW" ] && exit 0

# Never overwrite work that only exists on the server.
if ! git merge-base --is-ancestor "$OLD" "$NEW"; then
  log "server has commits that are not on origin/$BRANCH; skipping"
  notify "[자동 배포 중단] 서버에만 있는 커밋이 있어 배포하지 않았어요. 서버에서 확인이 필요해요."
  exit 1
fi
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  log "uncommitted changes on the server; skipping"
  notify "[자동 배포 중단] 서버에 커밋하지 않은 수정이 있어 배포하지 않았어요."
  exit 1
fi
if git log --format=%B "$OLD..$NEW" | grep -qF "[skip deploy]"; then
  log "skip requested"; exit 0
fi

SUBJECTS=$(git log --format='- %h %s' "$OLD..$NEW" | head -10)
TS=$(date +%Y%m%d-%H%M%S)
mkdir -p "$BACKUPS/$TS"
cp -a data/boss_bot.db "$BACKUPS/$TS/" 2>/dev/null
grep -v "^MAPLE_KEY_SECRET=" .env > "$BACKUPS/$TS/env"   # never next to the encrypted keys
chmod 700 "$BACKUPS" "$BACKUPS/$TS"
[ -d chroma_db ] && tar -C . -czf "$BACKUPS/$TS/chroma_db.tar.gz" chroma_db 2>/dev/null
echo "$OLD" > "$BACKUPS/$TS/HEAD"
ls -1dt "$BACKUPS"/20*/ 2>/dev/null | tail -n +$((KEEP_BACKUPS + 1)) | xargs -r rm -rf

REQ_BEFORE=$(git rev-parse "$OLD:requirements.txt")
git merge -q --ff-only "origin/$BRANCH" || { log "merge failed"; exit 1; }
REQ_AFTER=$(git rev-parse HEAD:requirements.txt)

rollback() {
  log "rolling back to $OLD: $1"
  git reset -q --hard "$OLD"
  [ "$REQ_BEFORE" != "$REQ_AFTER" ] && .venv/bin/pip install -q -r requirements.txt
  pm2 restart "$APP" --update-env >/dev/null 2>&1
  healthy && state="이전 버전으로 되돌렸어요." || state="이전 버전도 상태 점검에 실패했어요. 서버 확인이 필요해요."
  notify "[자동 배포 실패] $1
$state
$SUBJECTS"
  exit 1
}

if [ "$REQ_BEFORE" != "$REQ_AFTER" ]; then
  .venv/bin/pip install -q -r requirements.txt || rollback "패키지 설치 실패"
fi

TEST_OUT=$(env ANONYMIZED_TELEMETRY=false CHROMA_TELEMETRY=false timeout 900 \
  .venv/bin/python -m unittest discover -s tests -p 'test_*.py' 2>&1)
if ! echo "$TEST_OUT" | grep -q '^OK'; then
  rollback "테스트 실패: $(echo "$TEST_OUT" | grep -E '^(FAIL|ERROR):' | head -3 | tr '\n' ' ')"
fi

pm2 restart "$APP" --update-env >/dev/null 2>&1
healthy || rollback "재시작 후 상태 점검 실패"

log "deployed $NEW"
notify "[자동 배포 완료] $(git rev-parse --short HEAD) 반영
$SUBJECTS"
