# 자동 배포

`main`에 푸시하면 서버가 2분 안에 받아서 배포한다. 외부에서도 푸시만 하면 된다.
서버로 들어오는 포트는 열지 않는다. 서버가 GitHub에서 새 커밋을 받아 가는 방식이다.

## 동작

1. `origin/main`에 새 커밋이 있으면 DB, `.env`, `chroma_db`를 `~/bot-backups/<시각>/`에 백업한다(최근 10개 유지). 매일 백업은 `deploy/backup/`에 따로 있다.
2. 앞으로 당겨 받는다(fast-forward). 서버에만 있는 커밋이나 커밋하지 않은 수정이 있으면 배포하지 않고 알린다.
3. `requirements.txt`가 바뀌었으면 패키지를 설치한다.
4. 단위 테스트를 돌린다. 실패하면 이전 커밋으로 되돌린다.
5. PM2로 봇을 재시작하고 `/healthz`를 확인한다. 실패하면 이전 커밋으로 되돌리고 다시 재시작한다.
6. 결과를 카카오톡 셀프채팅(`REPORT_CHAT_ID`)으로 보낸다.

커밋 메시지에 `[skip deploy]`가 있으면 배포하지 않는다.

## 설치 (서버에서 한 번)

```bash
sudo cp deploy/auto-deploy/kakao-bot-deploy.service deploy/auto-deploy/kakao-bot-deploy.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kakao-bot-deploy.timer
```

## 확인

```bash
systemctl list-timers kakao-bot-deploy.timer
journalctl -u kakao-bot-deploy.service -n 50
sudo systemctl start kakao-bot-deploy.service   # 지금 바로 한 번 확인
```

자동 배포를 멈추려면 `sudo systemctl disable --now kakao-bot-deploy.timer`.
