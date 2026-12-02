# Development guide

Technical reference for the 온반봇 backend. For what the bot does and how to try it, see the
[README](../README.md) and [onbanbot.com](https://onbanbot.com). `CLAUDE.md` has the most detailed,
up-to-date architecture notes.

Stack: FastAPI, LangChain tool calling and a LangGraph agent (`retrieve → chat ⇄ tools → store`),
OpenAI `gpt-4o` by default (`CHAT_MODEL`, provider-agnostic via `app/llm_factory.py`), Chroma
(embedded) for summaries and per-user facts, SQLite for everything else (boss subsystem, FTS5
keyword recall, outbox, ops telemetry), optional PostgreSQL for webhook chat history.

## Project Structure

```text
app/
  api.py                # FastAPI routes
  config.py             # env-based settings
  dependencies.py       # shared singletons (llm, vectorstore, logger, buffers)
  graph.py              # LangGraph StateGraph: retrieve → chat ⇄ tools → store
  chat_log.py           # SQLite FTS5 (trigram) keyword recall over raw turns
  persona.py            # per-room persona evolution (weekly refresh)
  models.py             # request models
  prompts.py            # system prompts (A/B tone variants)
  user_identity.py      # stable per-user keys across nickname changes (user_alias)
  boss/                 # MapleStory guild-boss subsystem (schema in boss/db.py)
  assets/site/          # website artwork served from /site/<name>
  services/
    chat_service.py     # request flow, command routing, allowlist gate
    site.py             # public website (home, commands, notices)
    maple_power.py      # best-preset combat power, what-if, stat equivalents
    maple_watch.py      # MapleStory notices, ending events, !내보스
    maple_keys.py       # per-user Nexon API keys (Fernet, one-time link)
    watchers.py         # FeatureWatcher: background loop for self-acting features
    condition_alerts.py # stock / rain alerts
    plan_detect.py      # plan detection -> reminder suggestion
    dutch_pay.py        # bill splitting
    summary_service.py  # !요약 (missed messages or a period)
    patch_notes.py      # bot update announcements after a deploy
    room_access.py      # !사용신청 / !방승인 / !사용시작 room approval
    report_service.py   # ops report
  tools/                # 46 LangChain tools, registered in tools/__init__.py
langgraph.json          # LangGraph dev config (registers graph as "agent")
main.py                 # FastAPI entrypoint (uvicorn main:app)
```

## Requirements

- Python 3.10+
- PostgreSQL (for KakaoTalk webhook chat history — dev UI uses LangGraph in-memory thread store, so SQLite is fine)
- OpenAI API key
- (Recommended) Naver Developers credentials for Korean search (free 25k queries/day)
- (Recommended) Tavily API key for global web search (free 1k queries/month)
- (Optional) OpenWeather API key for the weather tool
- (Optional) Nexon API key for MapleStory tool
- (Optional) Korea Investment API credentials for KRX stock quotes

## Quick Start

### 1) Create virtualenv and install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Web crawling (news / URL reading / web fallbacks) needs the Playwright browser.
# Without this, crawl4ai fails with "Executable doesn't exist ... chrome-headless-shell".
.venv/bin/playwright install chromium chromium-headless-shell
sudo .venv/bin/playwright install-deps chromium   # system libs (Linux)
```

### 2) Configure environment

```bash
cp .env.example .env
# then edit .env
```

### 3) Start dependencies (optional via Docker)

```bash
docker compose up -d db   # Chroma is embedded; the chromadb service is unused
```

### 4) Run server

```bash
.venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000
```

## Dev Chat UI (LangGraph)

For local interactive testing of the full agent pipeline (RAG + tools + memory) without going through the KakaoTalk webhook, run the LangGraph dev server and connect Agent Chat UI to it.

### 1) Get API keys

- Naver: https://developers.naver.com/apps — register an app, enable 검색 API → set `NAVER_CLIENT_ID`, `NAVER_CLIENT_SECRET`
- Tavily: https://app.tavily.com → set `TAVILY_API_KEY`

### 2) Run the dev server

```bash
.venv/bin/langgraph dev --port 2024 --no-browser
```

This loads `langgraph.json` and serves the graph (id: `agent`) defined in `app/graph.py`.

### 3) Connect Agent Chat UI

Open https://agentchat.vercel.app/ and configure:
- **Deployment URL**: `http://127.0.0.1:2024`
- **Assistant/Graph ID**: `agent`
- **LangSmith API Key**: leave blank

The graph mirrors the webhook pipeline:

```
START → retrieve (Chroma summaries + FTS keyword recall + user facts + persona)
      → chat (LLM with system prompt + tools)
      ↔ tools (search/weather/stock/maplestory)
      → store (extract per-user facts; raw turns go to FTS, not embedded)
      → END
```

Per-thread defaults `room_id`/`sender` come from `PLAYGROUND_ROOM_ID` / `PLAYGROUND_SENDER` env vars and can be overridden via Agent Chat UI's configurable params.

## PM2 Deployment

This project includes `ecosystem.config.js`.

```bash
npx pm2 start ecosystem.config.js
npx pm2 logs kakao-talk-ai-bot
npx pm2 restart kakao-talk-ai-bot --update-env
```

## API

### `POST /chat`

Request:

```json
{
  "room_id": 123,
  "room": "My Room",
  "msg": "삼성전자 주가 알려줘",
  "sender": "Alice",
  "is_command": true
}
```

Response:

```json
{
  "answer": "..."
}
```

Behavior:
- If `room_id` is not in allowlist, bot returns empty answer.
- If `is_command` is `false`, message is buffered only.
- If `is_command` is `true`, bot retrieves context + history and responds.
- If message starts with supported boss command, boss command is handled directly.

### `GET /s/{publicToken}`
- Read-only settlement page for mobile view.
- No login required in MVP.

## Boss Commands

- `!보스매주 [bossName]`
- `!보스해제 [bossName]`
- `!보스시간 [bossName] [dayOfWeek] [HH:mm]`
- `!이번주보스`
- `!드랍 [itemName] [price]`
- `!드랍 [bossName] [itemName] [price]`
- `!정산 [bossName] [memberCount]`
- `!정산완료 [settlementCode]`
- `!정산목록`

Examples:
- `!보스매주 검마`
- `!보스해제 검마`
- `!보스시간 검마 토요일 22:00`
- `!드랍 루컨마 84억`
- `!드랍 검마 몽벨 220억`
- `!정산 검마 4`
- `!정산완료 B105`

## Reminders

Recurring/one-shot reminders are LLM tools, not commands — just say
`!매일 아침 8시에 날씨 알려줘` or `!매주 월요일 9시에 ~`. (The former `!매일*` commands were retired.)

## Ops Report (operator)

- `!리포트 [오늘|주간|N일]` — requests per room, estimated cost, tool latency/failures, images,
  user corrections, injection blocks, reminder deliveries. Allowed for `ADMIN_SENDERS`,
  inside `ADMIN_ROOM_ID`, or in the bot's self-chat (`REPORT_CHAT_ID`).
- Scheduled: daily at `COST_REPORT_HOUR`, weekly on `REPORT_WEEKLY_WEEKDAY`, over `REPORT_CHANNELS`
  (`email` via SMTP alert settings, `kakao` via `bot_outbox` → `REPORT_CHAT_ID`).
- Data: `llm_usage`, `ops_event` (turn/tool latency, throttles), `feedback_log`, `audit_log`.

### Room management

- `GET /rooms`
- `POST /rooms/{room_id}`
- `DELETE /rooms/{room_id}`

### Debug

- `POST /debug` echoes raw request JSON.

### Bot Outbox (Kakao sender bridge)

- `GET /bot/outbox?bot_id=main&limit=10`
  - Returns `PENDING` messages with `scheduled_at <= now`.
  - Response items: `id`, `room_id`, `room_name`, `message`.
- `POST /bot/outbox/{id}/ack`
  - Body: `{"status":"SENT"}` or `{"status":"FAILED"}`
  - Marks outbox delivery result. `SENT` sets `sent_at`.

Delivery model:
- Backend scheduler never sends KakaoTalk directly.
- Scheduler writes reminders to `bot_outbox`.
- Android Kakao script polls `/bot/outbox`, calls `Api.replyRoom(room_name, message)`, then `ack`.

### Iris Bridge (redroid — phone replacement)

- `POST /iris` — webhook target for the [Iris](https://github.com/dolidolih/Iris) bridge; converts
  the payload to `KakaoMsg` and runs the same pipeline. Replies go back via Iris `POST /reply`.
- `GET /iris/rooms` — current `chat_id -> room_id` mapping (`IRIS_ROOM_MAP` 작성용).
- `ENABLE_IRIS_SENDER=true` — the backend delivers `bot_outbox` rows itself through Iris
  (replaces phone polling; exact-time delivery for reminders and reports).
- 답장(reply, KakaoTalk type 26) attachments are parsed: the quoted text and author are passed
  to the agent; `IRIS_REPLY_TO_BOT_IS_COMMAND=true` makes replies to bot messages count as `!`.
- `@멘션` attachments are parsed: mentioned members' facts are loaded for the answer, and
  `@봇이름 질문` counts as `!` (`IRIS_MENTION_IS_COMMAND=true`).
- Stable identity: members rename themselves daily, so `sender` is not an identity. Every inbound
  message records `(room_id, user_id, sender)` in `user_alias`; per-user facts carry a `user_key`
  and lookups match every alias (`app/user_identity.py`). `room_member` only maps `user_id` to the
  current name for naming mentions and reply targets (`app/services/member_service.py`).
- Message types are classified (`classify_message`): emoticon-only and system-feed rows are dropped;
  video/audio/file/location/contact/schedule become placeholders like `(파일: a.pdf)` in the room
  buffer; KakaoTalk's own `created_at` is used as the log timestamp and for the inbound-delay metric.
- Setup guide: `deploy/iris/README.md` (redroid compose, kernel prereqs, room_id 연속성 매핑, 전환 절차).

## Tests

```bash
env ANONYMIZED_TELEMETRY=false CHROMA_TELEMETRY=false \
.venv/bin/python -m unittest discover -s tests -p 'test_*.py' -v
```

## Notes

- For the KakaoTalk webhook (`uvicorn main:app`), `DB_CONNECTION_STRING` must point to a reachable PostgreSQL instance.
- For local dev (`langgraph dev`), SQLite is fine — set `DB_CONNECTION_STRING=sqlite:///./data/chat_history.db`.
- Chroma persistent data is stored in `./chroma_db` (shared between webhook and dev UI for cross-session memory).
- Memory model: recency via `SQLChatMessageHistory`; long-term semantic recall via Chroma `context_summary` docs; verbatim/keyword recall via SQLite FTS5 (`app/chat_log.py`, trigram); per-user facts loaded all-by-key from Chroma. Raw conversation turns are not embedded (avoids cost, noise, and stale-data recall).
- Search tools: `naver_search` is preferred for Korean topics (faster indexing for same-day news); `web_search` (Tavily) is for global/English content. The system prompt routes the agent between them.
- Chat models are built by `app/llm_factory.py`. `CHAT_MODEL` / `LIGHT_MODEL` / `FACT_MODEL` accept
  `"<model>"` (OpenAI) or `"<provider>:<model>"`; non-OpenAI providers need their `langchain-<provider>`
  package and API key (separate billing). `LLM_FALLBACK_MODEL` is tried when the primary call raises.
- Stock tool uses multiple sources/fallbacks (KIS → Yahoo → Naver → Tavily on 429); for best KRX reliability, set KIS credentials.
- Boss MVP schema is in `migrations/001_boss_mvp.sql` and auto-initialized on startup.
- Outbox/room metadata schema is in `migrations/002_outbox_and_room_metadata.sql` and auto-initialized on startup.

## Room approval (`app/services/room_access.py`)

New rooms are not answered until the admin approves them. Rooms in `ALLOWED_ROOMS` are always allowed.

1. A visitor opens a 1:1 open chat with the bot (`BOT_OPEN_CHAT_URL`, linked from the website) and
   sends `!사용신청 [room name or open-chat link]`. The request goes to `REPORT_CHAT_ID` at once.
2. `!방승인 N` sends a one-time code (valid `CODE_DAYS`) back to that chat; `!방거절 N` declines.
3. In the target room, `!사용시작 CODE` adds the room to `settings.allowed_rooms` and stores it in
   `approved_room` (reloaded at startup). `!방목록` lists requests and rooms, `!방해제 ROOM_ID` revokes.

A `!` message in an unapproved room gets a short hint at most once a day.

## Patch notes (`app/services/patch_notes.py`)

After a deploy, once the new version has been up for 30 minutes (outside 22:00 to 10:00 KST), the
watcher reads the commits since the last announced one, asks `LIGHT_MODEL` to keep only member-facing
changes, and posts them to rooms with `!패치노트 켜기` and to the website notices. Put
`[no patch note]` in a commit message to leave it out. The first run only records HEAD.

## Website and deploys

- `https://onbanbot.com` is served by the same app through a Cloudflare named tunnel. Only `/`,
  `/commands`, `/notices`, `/privacy`, `/s/*`, `/maple/key/*` and `/site/*` are reachable from outside.
- Deploys are pull-based: a systemd timer on the server fast-forwards to `origin/main`, runs the
  tests and restarts PM2, rolling back on failure. See `deploy/auto-deploy/README.md`.

## Personal data and secrets

The public summary is the website's `/privacy` page; update it when storage or retention changes.

- Personal Nexon API keys: entered only on the one-time HTTPS page, checked against Nexon, Fernet-encrypted
  with `MAPLE_KEY_SECRET`, tied to the KakaoTalk user id (never a nickname), never logged or passed to the LLM.
  Keys unused for 90 days and link rows a day past expiry are purged daily (`maple_keys.purge_stale`).
- `MAPLE_KEY_SECRET` lives in the server `.env` and the owner's password manager only. Backups strip it, so a
  leaked backup does not expose the keys. Rotate it with `scripts/rotate_maple_key_secret.py [--apply]`.
- `.env`, `data/*.db` and `~/bot-backups` are owner-only (600/700); the backup and deploy scripts use `umask 077`.
- Raw chat logs are kept without a time limit unless `CHAT_LOG_RETENTION_DAYS` is set.
