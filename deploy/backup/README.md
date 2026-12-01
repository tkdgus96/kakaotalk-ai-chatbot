# 매일 백업

봇이 다시 만들 수 없는 데이터를 매일 새벽 4시 30분에 압축 파일 하나로 백업한다.
서버의 `~/bot-backups/daily/`에 14일치를 남긴다.

| 들어가는 것 | 설명 |
|---|---|
| `data/*.db` | 보스, 알림, 대화 키워드 기록, 공지, 방 승인 등. 실행 중에도 SQLite 백업 API로 복사한다 |
| `chroma_db/` | 사람별 기억과 대화 요약 |
| `chat_db.sql.gz` | Postgres에 있는 최근 대화 기록 (`postgres_db` 컨테이너가 떠 있을 때) |
| `env` | `.env` (API 키 포함) |
| `maple_key_secret` | 넥슨 개인 키 암호화 키 사본. 이게 없으면 등록된 개인 키를 못 읽는다 |

자동 배포(`deploy/auto-deploy`)도 배포 직전에 DB, `.env`, `chroma_db`를 따로 백업한다. 이 백업은 최근 10번의 배포분만 남는다.

## 설치 (서버에서 한 번)

```bash
sudo cp deploy/backup/kakao-bot-backup.service deploy/backup/kakao-bot-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kakao-bot-backup.timer
sudo systemctl start kakao-bot-backup.service      # 지금 한 번 실행
ls -lh ~/bot-backups/daily/
```

실패하면 카카오톡 리포트 방(`REPORT_CHAT_ID`)으로 "[백업 실패]" 알림이 온다.

## 서버 밖으로 보내기 (권장)

서버 노트북 안에만 있으면 노트북이 고장 났을 때 백업도 같이 잃는다.
[rclone](https://rclone.org)으로 Cloudflare R2나 Google Drive 같은 곳에 함께 올릴 수 있다.

1. 서버에 rclone을 설치하고 `rclone config`로 저장소를 등록한다 (예: 이름 `r2`).
2. `.env`에 아래 두 줄을 넣는다.

   ```
   BACKUP_RCLONE_REMOTE=r2:onban-backup
   BACKUP_PASSPHRASE=<길고 무작위인 문자열>
   ```

압축 파일에 API 키가 들어 있어서, 올리기 전에 `BACKUP_PASSPHRASE`로 암호화한다. 이 문자열을 잃으면 외부 백업을 풀 수 없으니 서버 밖에 따로 적어 둔다.

## 복원

```bash
mkdir /tmp/restore && tar -xzf ~/bot-backups/daily/bot-<시각>.tar.gz -C /tmp/restore
# 외부 백업이면 먼저 복호화
openssl enc -d -aes-256-cbc -pbkdf2 -pass env:BACKUP_PASSPHRASE -in bot-<시각>.tar.gz.enc -out bot.tar.gz

npx --no-install pm2 stop kakao-talk-ai-bot
cp /tmp/restore/data/*.db data/
rm -rf chroma_db && cp -a /tmp/restore/chroma_db .
cp /tmp/restore/env .env
gunzip -c /tmp/restore/chat_db.sql.gz | docker exec -i postgres_db psql -U sang chat_db
npx --no-install pm2 start kakao-talk-ai-bot
```
