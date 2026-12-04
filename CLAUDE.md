# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

KakaoTalk AI chatbot backend. A FastAPI server that receives KakaoTalk group-chat messages via `POST /chat` and replies using OpenAI **gpt-4o** by default (`CHAT_MODEL`, built via `app/llm_factory.py`) through a LangGraph agent pipeline (LangChain tool-calling). It has long-term memory, per-user facts, evolving room personas, web/weather/stock/MapleStory tools, and a MapleStory guild-boss scheduling subsystem. A KakaoTalk bridge (Android script) delivers replies and polls an outbox for scheduled reminders.

## Tech Stack

- **Python 3.10+** with venv at `.venv/`
- **FastAPI** + **Uvicorn** (HTTP server)
- **LangChain** + **langchain-openai** + **LangGraph** (agent graph)
- **Chroma** (embedded, `./chroma_db`) — semantic memory
- **SQLite** (`./data/`) — boss subsystem, room persona, FTS5 keyword recall
- **PostgreSQL** (optional) — `SQLChatMessageHistory` for the webhook path
- **Pydantic** (request validation)

## Commands

```bash
source .venv/bin/activate
pip install -r requirements.txt

# Webhook server (port 8000)
python main.py            # or: uvicorn main:app --host 0.0.0.0 --port 8000 --reload

# LangGraph dev UI (Agent Chat UI); graph id must be "agent"
.venv/bin/langgraph dev --port 2024 --no-browser

# Offline unit tests (no network)
env ANONYMIZED_TELEMETRY=false CHROMA_TELEMETRY=false \
  .venv/bin/python -m unittest discover -s tests -p 'test_*.py'

# Golden-set agent eval (needs OPENAI_API_KEY + network)
.venv/bin/python -m tests.eval.run_eval [--filter <id>] [--variant default|formal|playful]

# Postgres (optional, webhook chat history)
docker compose up -d db
```

## Architecture

Modular `app/` package. Entry: `main.py` → `app.create_app()`.

Request flow (`app/services/chat_service.py:handle_chat`):
1. Boss commands (`!보스…`, `!정산…`) are parsed and short-circuit before the LLM.
2. Room allowlist gate (`settings.allowed_rooms`); non-allowed rooms get an empty reply.
3. Every inbound user message is indexed for keyword recall (`app/chat_log.py`, FTS5).
4. Non-command messages are buffered; at `buffer_size` they're LLM-summarized into Chroma.
5. Command messages (`is_command=True`) run the **LangGraph pipeline** (`app/graph.py`):
   `START → retrieve → chat ⇄ tools → store → END`.

LangGraph nodes:
- **retrieve** — loads memory for the room/sender: semantic search over `context_summary` docs (Chroma), keyword recall over raw turns (SQLite FTS5), all user facts by key (Chroma metadata `.get`), and the room persona.
- **chat** — the chat model (`CHAT_MODEL`, default gpt-4o; optional `LLM_FALLBACK_MODEL`) with the system prompt (`app/prompts.py`, A/B tone variants) + injected memory + the replied-to message (`quoted_context`, KakaoTalk 답장), bound to tools.
- **tools** — 53 tools registered in `app/tools/__init__.py`: search (`naver_search`, `web_search` grounded via OpenAI Responses → Tavily; `WEB_SEARCH_MODEL`, default gpt-6-luna with reasoning `low`), weather, stocks/finance, MapleStory (character lookup with best-preset combat power, spec what-if, stat conversion table, growth, guild ranking, events), chat-history recall and chat statistics (`chat_stats`: people / room / me; chat tools take the room from the injected config, never from the LLM), URL reading/research, background deep research, memory, one-shot + recurring reminders, condition alerts (stock price, rain), bill splitting, star force / potential simulators (`starforce_simulate`, `cube_simulate`), meal recommendation context (`recommend_menu`: meal, season, live weather, the user's last-7-day picks and a weighted shortlist from `app/services/menu_pick.py`; the model picks, the reply's menu name is recorded for dedup) and random choice (`pick_one`, same code as `!골라`), lotto numbers and odds (`lotto_numbers`, `lotto_odds`, `app/services/lotto.py`), image generate/analyze, `show_bot_picture` (the bot's own look: website art or the live Nexon sprite of 온반), calculator/wikipedia/currency/units/date.
- **store** — extracts persistent per-user facts (`FACT_MODEL`, default gpt-4o-mini) into the `user_profile` Chroma collection. Raw turns are **not** embedded.

Per-turn telemetry (`app/services/ops_service.py`): turn latency and every tool call (latency, hard/soft failure) go to the SQLite `ops_event` table via a LangChain callback attached in `handle_chat`. Corrections (`feedback_service.maybe_log_correction`) only count when they come from a member within 2 minutes of the bot's last LLM answer in that room, 10 minutes for a !message or a KakaoTalk reply to the bot. `app/services/report_service.py` aggregates it with `llm_usage` (cost estimate: cached input at the cached rate, web search calls at $0.01 each on top of tokens; see `usage_service.py`)/`feedback_log`/`audit_log` into the ops report (`!리포트`, scheduled daily/weekly from the health monitor; email + KakaoTalk self-chat).

The same graph backs both the webhook and the `langgraph dev` UI.

Backstops in the chat node: a notification request answered without a tool ("알려줄게") is retried with a required tool call, and fresh-fact questions answered from memory are retried with a tool. Both skip once a tool already answered in the turn (`_already_forced`), otherwise the tool would run twice.

### Chat statistics (`app/services/room_stats.py`)

Counted from the raw chat log, no LLM. `Resolver` credits each message to the user id that wore the nickname at that moment (user_alias first_seen..last_seen), shows the latest nickname, and drops the bot account (names `온반봇`/`Iris`/`IRIS_SELF_NAMES` and its Iris user id). Every per-person count (participation, `!방통계`, `!내통계`, the weekly `!방리포트`, the mini-game boards in `game_stats.py`) must go through it, otherwise one member splits into many rows. Photos are logged as `(사진)` or, from older bridges, plain `사진`.

### Self-acting features (`app/services/watchers.py`)

`FeatureWatcher` (started in `app/__init__.py`, `ENABLE_FEATURE_WATCHER`) runs every minute and posts through `bot_outbox`:
- MapleStory notices every 10 min and events ending within 3 days at 10:00 (`app/services/maple_watch.py`; per-room switches in `room_feature`, `app/services/room_features.py`). `!메이플알림 켜기` sends only important ones (`is_important`: every update note, with a light-model summary of big ones; Sunday Maple; client patch, emergency or extended maintenance; showcases); `!메이플알림 전체` sends every notice. Sunday Maple is a poster, so its first `<img>` (`notice_image`) is stored in `bot_outbox.image_url` and the Iris sender downloads and sends it after the text (the legacy phone poller ignores it).
- Bot patch notes (`app/services/patch_notes.py`): after a deploy has been up 30 min (not 22:00 to 10:00), commits since the last announced sha are turned into member-facing notes by the light model and posted to `!패치노트 켜기` rooms and the website notices. `[no patch note]` in a commit message skips it.
- The owner's weekly bosses on Wednesday 21:00 to `REPORT_CHAT_ID`.
- The weekly room report on Monday 10:00 to rooms that ran `!방리포트 켜기`.

`!내보스` (scheduler API answers only for the API key's own account): users register their own Nexon key through a one-time link (`/maple/key/{token}`, 10 min, `app/services/maple_keys.py`). The key is checked against `character/list`, Fernet-encrypted with `MAPLE_KEY_SECRET` and tied to the KakaoTalk user id; `!내보스 키삭제` removes it. Links are only issued when `PUBLIC_BASE_URL` is https (`MAPLE_KEY_ALLOW_HTTP` for local tests). Admins without a personal key fall back to the bot's key. Key policy (public at `/privacy`): keys are tied only to the Iris user id (`maple_keys.user_key(sender_id)`, never a nickname), `last_used_at` is updated on each `!내보스` and keys unused for 90 days plus expired link rows are purged daily at 04:00 by the watcher; backups strip `MAPLE_KEY_SECRET` from `.env` copies and must never hold it next to the DB; `.env`, DBs and backups are owner-only (600/700); rotate the secret with `scripts/rotate_maple_key_secret.py`. Nexon's OpenID login ("게임 데이터 활용 로그인") would replace only the page, but it is limited to designated partner services.
- Condition alerts (`condition_alert`, `app/services/condition_alerts.py`): stock prices every 5 min, rain at each alert's hour. Checked by code, no LLM.

Plan detection (`app/services/plan_detect.py`, `!약속감지 켜기`): plan-like messages (regex prefilter, then the light model extracts the date expression; the date itself is resolved by `app/tools/reminder.py:_parse_when`) get a "[약속 알림 #N]" suggestion; replying "응" to it registers the reminder in `handle_chat` without the LLM.

Room approval (`app/services/room_access.py`): rooms outside `ALLOWED_ROOMS` must be approved. A visitor sends `!사용신청 [room]` from a 1:1 open chat (`BOT_OPEN_CHAT_URL`, linked from the website); the admin gets it in `REPORT_CHAT_ID` and answers `!방승인 N`, which sends a one-time code back; `!사용시작 CODE` in the target room adds it to `settings.allowed_rooms` (persisted in `approved_room`, loaded at startup). The request chat itself is never approved.

`!요약` without arguments summarizes what the sender missed since their last message (matched over all `user_alias` nicknames), falling back to today when fewer than 5 messages were missed.

### Public website and tunnel

`https://onbanbot.com` (also `www.` and `bot.`) is a Cloudflare named tunnel (`onban-bot`, systemd `cloudflared` on the server, config `/etc/cloudflared/config.yml`). Its ingress only forwards `/`, `/commands`, `/notices`, `/privacy`, `/robots.txt`, `/sitemap.xml`, `/s/*`, `/maple/key/*` and `/site/*`; the app adds a second lock (`app/__init__.py:is_tunnel_request_allowed`) that rejects any request carrying Cloudflare headers outside those paths, so `/chat`, `/iris` and `/bot/outbox` stay local. The website (`app/services/site.py`) shows features, commands, notices and the privacy notice (`/privacy`, keep it in line with the code when storage or retention changes); admins post notices with `!공지등록 [공지|업데이트] 제목 | 본문`. Search engines: `/robots.txt` and `/sitemap.xml` (`site.SITEMAP_PATHS`) come from `site.py`, every page has a canonical link to `https://onbanbot.com`, and `GOOGLE_SITE_VERIFICATION` adds the Search Console meta tag. Every page must keep "Data based on NEXON Open API." and the not-affiliated-with-NEXON line (Open API terms 제5조 ④, 제6조 ④). Site artwork (the character 온반) lives in `app/assets/site/` and is served from `/site/<name>`, whitelisted by `site.SITE_IMAGES`; a new image must be added there and the file is optional (pages fall back without it).

Deploys are pull-based: a systemd timer on the server (`kakao-bot-deploy.timer`, every 2 min) runs `deploy/auto-deploy/auto-deploy.sh`, which fast-forwards to `origin/main`, backs up the DB and `.env`, runs the unit tests, restarts PM2 and rolls back if tests or `/healthz` fail. Pushing to main therefore ships to the live bot; put `[skip deploy]` in a commit message to hold it. See `deploy/auto-deploy/README.md`.

### Star force and potential simulators (`app/services/maple_sim.py`)

`!스타포스 [레벨] [현재] [목표] (돌려)` and `!큐브 (윗잠|에디|소울) [부위] [레벨] [목표...] (돌려)` are answered by code before the LLM; natural-language questions reach the same code through the `starforce_simulate` / `cube_simulate` tools. Expected values are exact (star force: absorbing Markov chain; potential: every 3-line combination with Nexon's line caps), luck percentiles come from sampling, and "돌려" samples one run. Star force odds/costs and potential tier-up rates, pity and meso costs are constants in the module with their Nexon notice numbers (Update/767, 799, 737, 746, 813); option tables are `app/assets/maple_cube_rates.json`, refreshed with `scripts/fetch_cube_rates.py` from Nexon's official probability pages. Star force is computed for the cheapest play by default: policy iteration picks destroy prevention at 15~17★ and, after each destroy, a full trace recovery (spares + mesos) or the 12★ recovery (one spare); events (shining etc.) apply only when the user names them, and the spare price (노작값) defaults to 0. The star force cost formula and the recovery meso table (`_RECOVERY_200`, level³ scaling, from starforce.site) come from community tools; Nexon does not publish them.

### MapleStory combat power (`app/services/maple_power.py`)

Rebuilds the stat sheet from ~17 Nexon documents per character and evaluates every equipment/hyper/ability/union preset combination; the result is calibrated against Nexon's value for the worn presets. Weapon attack is normalised to the same-tier bow (star force rule for stars 1-15). Set membership for other presets comes from `app/assets/maple_sets.json`. Event buffs are detected from grade-0 skill text; only class skills are listed (`_CLASS_SKILLS`). Xenon and Demon Avenger have their own stat formulas and class constants.

### Memory model

- **Recency** — `SQLChatMessageHistory` (last `max_history_messages`, Postgres or SQLite); older history is transiently summarized.
- **Long-term semantic** — `context_summary` docs in the Chroma `chat_history` collection, produced by buffer flushes; embeddings catch paraphrase.
- **Keyword/verbatim** — SQLite FTS5 (`chat_log_fts`, trigram tokenizer) over raw inbound messages (`app/chat_log.py`); exact-substring recall, no embeddings. Complements the semantic path.
- **Per-user facts** — `user_profile` Chroma collection, loaded **all by key** (room + user identity), not ranked — so constraints (allergies, etc.) are never dropped from the top-k.
- **Room persona** — `room_persona` SQLite table, refreshed weekly (`app/persona.py`).

### User identity (`app/user_identity.py`)

Members of the main room keep their body weight in their KakaoTalk nickname and edit it daily, so `sender` is **not** an identity (one person produced 20 distinct `sender` strings). The Iris webhook carries a stable `json.user_id`, which flows `parse_iris_webhook` → `KakaoMsg.user_id` → graph config → `ChatState`. Every inbound message upserts `(room_id, user_id, sender)` into the `user_alias` table, and new facts get a `user_key` (= `str(user_id)`) metadata field next to the display-only `sender`. Fact lookups (`_load_user_facts`, `!기억`, memory tools) match `user_key OR sender IN <every alias>`, so a rename no longer orphans memory. Everything falls back to nickname-only behaviour when `user_id` is absent (legacy `POST /chat`, `langgraph dev`). `scripts/backfill_user_alias.py` is a one-shot, dry-run-by-default heuristic for pre-`user_id` history (groups nicknames by base name after stripping the weight suffix).

Raw conversation turns are intentionally **not embedded** (avoids embedding cost, low-precision fragment retrieval, and stale-data recall such as weeks-old stock prices); FTS handles their keyword recall instead.

### Boss subsystem (`app/boss/`)

MapleStory guild-boss MVP: weekly boss registration, per-week schedules, Thursday-reset and 30-min pre-boss reminders (KST scheduler), drop registration (억/만 mesos parser), settlement creation/completion, and a public read-only settlement page (`/s/{token}`). Reminders are written to a `bot_outbox` table that the Kakao bridge polls (`/bot/outbox`) and acks — the backend never pushes to KakaoTalk directly. Schema is created by `init_schema()` in `app/boss/db.py`; the SQL files in `migrations/` are documentation only and may lag the real schema.

## Configuration

All config is env-based via `app/config.py` (`.env`; see `.env.example`). Notable keys: `OPENAI_API_KEY`, `DB_CONNECTION_STRING`, `ALLOWED_ROOMS`, `NAVER_CLIENT_ID/SECRET`, `TAVILY_API_KEY`, `OPENWEATHER_API_KEY`, `NEXON_API_KEY`, `KIS_APP_KEY/SECRET`, `CHAT_MODEL`/`LIGHT_MODEL`/`FACT_MODEL`/`LLM_FALLBACK_MODEL` (model specs, see `app/llm_factory.py`), `REPORT_CHANNELS`/`REPORT_CHAT_ID`/`ADMIN_SENDERS` (ops report), plus boss / playground / prompt-variant tuning.

## Notes / gotchas

- GitHub account discipline: commits and pushes for this repository must use the personal GitHub account `tkdgus96`. Do not use the company account `tkdgus9610`. Before committing or pushing, verify `git config user.name`, `git config user.email`, and `git remote -v` point to `tkdgus96`.
- Chroma is **embedded** (`./chroma_db`); the `chromadb` service in `docker-compose.yml` is unused — the app never connects to it.
- `docker-compose.yml` Postgres credentials are hardcoded dev defaults — do not reuse in production.
- Chroma calls on async paths must be wrapped in `asyncio.to_thread` (see `app/graph.py` / `app/chat_log.py`).
- FTS5 trigram needs SQLite ≥ 3.34; `init_chat_log_schema()` degrades to a no-op if unavailable.
- `POST /rooms`, `/debug`, `/iris`, and `/bot/outbox` accept a shared token only when `BOT_SHARED_TOKEN` is set; `/chat` is always unauthenticated — fine behind a trusted bridge, not for public exposure.
- Iris echo filter: the bot's own messages are dropped, except trigger-prefixed commands typed in the bot's self-chat (`HEALTH_SELF_CHAT_ID`/`REPORT_CHAT_ID`), so `!리포트` works there.
- Iris payload parsing (`app/services/iris_service.py`): `classify_message` maps KakaoTalk `type` to a kind (emoticon/feed dropped; file/video/audio/location/etc. become placeholder text), `_extract_quote` (답장), `_extract_mentions` (@멘션 user_ids), `_parse_sent_at` (KakaoTalk `created_at`). `KakaoMsg` carries `sender_id`, `sent_at`, `mentioned_names`, `msg_kind`, `quoted_*`.
- Member identity: per-user data is keyed by `app/user_identity.py` (user_alias + user_key). `app/services/member_service.py` only tracks `user_id -> current name` per room for naming @mentions and reply targets (`name_for`/`names_for`); `migrate_sender_name` exists but is not called, because members change nicknames daily and reuse each other's old ones.
