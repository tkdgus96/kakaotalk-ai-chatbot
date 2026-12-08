import sqlite3
from contextlib import contextmanager
from pathlib import Path

from app.config import settings


def _sqlite_path_from_url(url: str) -> str:
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        raise ValueError("Only sqlite URLs are supported for boss feature DB")
    return url[len(prefix) :]


def ensure_parent_dir(path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)


@contextmanager
def get_conn():
    db_url = settings.boss_db_url
    db_path = _sqlite_path_from_url(db_url)
    ensure_parent_dir(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_schema() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
CREATE TABLE IF NOT EXISTS weekly_boss (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id INTEGER NOT NULL,
  boss_name TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(room_id, boss_name)
);

CREATE TABLE IF NOT EXISTS boss_schedule (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  weekly_boss_id INTEGER NOT NULL,
  room_id INTEGER NOT NULL,
  boss_name TEXT NOT NULL,
  week_start_date TEXT NOT NULL,
  scheduled_at TEXT NOT NULL,
  reminder_sent_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(room_id, boss_name, week_start_date),
  FOREIGN KEY (weekly_boss_id) REFERENCES weekly_boss(id)
);

CREATE TABLE IF NOT EXISTS boss_drop (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  boss_schedule_id INTEGER NOT NULL,
  room_id INTEGER NOT NULL,
  boss_name TEXT NOT NULL,
  item_name TEXT NOT NULL,
  price_mesos INTEGER NOT NULL,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY (boss_schedule_id) REFERENCES boss_schedule(id)
);

CREATE TABLE IF NOT EXISTS settlement (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  settlement_code TEXT NOT NULL UNIQUE,
  public_token TEXT NOT NULL UNIQUE,
  boss_schedule_id INTEGER NOT NULL,
  room_id INTEGER NOT NULL,
  boss_name TEXT NOT NULL,
  total_price_mesos INTEGER NOT NULL,
  member_count INTEGER NOT NULL,
  price_per_member_mesos INTEGER NOT NULL,
  status TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  completed_at TEXT,
  FOREIGN KEY (boss_schedule_id) REFERENCES boss_schedule(id)
);

CREATE TABLE IF NOT EXISTS scheduler_state (
  state_key TEXT PRIMARY KEY,
  state_value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_room (
  room_id INTEGER PRIMARY KEY,
  room_name TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id INTEGER NOT NULL,
  room_name TEXT NOT NULL,
  message TEXT NOT NULL,
  status TEXT NOT NULL,
  scheduled_at TEXT NOT NULL,
  sent_at TEXT,
  dedup_key TEXT UNIQUE,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS room_persona (
  room_id INTEGER PRIMARY KEY,
  persona_text TEXT NOT NULL,
  sample_size INTEGER NOT NULL,
  computed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recurring_reminder (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id INTEGER NOT NULL,
  fire_hour INTEGER NOT NULL,
  fire_minute INTEGER NOT NULL,
  template TEXT NOT NULL,
  start_date TEXT NOT NULL,
  created_by TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  dynamic INTEGER NOT NULL DEFAULT 0,
  days_of_week TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS iris_room_map (
  chat_id INTEGER PRIMARY KEY,
  room_id INTEGER NOT NULL,
  room_name TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Nickname history per stable Iris user_id. Members rename constantly (they
-- keep their weight in the nickname), so `sender` alone is not an identity;
-- this table lets fact lookups recover memory stored under older nicknames.
CREATE TABLE IF NOT EXISTS user_alias (
  room_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  sender TEXT NOT NULL,
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  PRIMARY KEY (room_id, user_id, sender)
);
CREATE INDEX IF NOT EXISTS idx_user_alias_sender ON user_alias(room_id, sender);

CREATE TABLE IF NOT EXISTS llm_usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id INTEGER,
  sender TEXT,
  kind TEXT NOT NULL,            -- chat | vision | image_gen | fact | summary | persona | topics
  model TEXT,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  cached_tokens INTEGER NOT NULL DEFAULT 0,  -- part of prompt_tokens billed at the cached rate
  est_cost_usd REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_created ON llm_usage(created_at);

CREATE TABLE IF NOT EXISTS usage_counter (
  scope_key TEXT NOT NULL,       -- e.g. "image_gen:<sender>" or "chat:<room_id>"
  window_key TEXT NOT NULL,      -- e.g. "2026-08-29" (day) or "2026-08-29T21:30" (minute)
  count INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (scope_key, window_key)
);

CREATE TABLE IF NOT EXISTS room_facts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id INTEGER NOT NULL,
  subject TEXT NOT NULL,
  predicate TEXT NOT NULL,
  object TEXT NOT NULL,
  source_sender TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_room_facts_room ON room_facts(room_id);

CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  action TEXT NOT NULL,
  room_id INTEGER,
  sender TEXT,
  detail TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id INTEGER,
  sender TEXT,
  correction TEXT,
  prev_question TEXT,
  prev_answer TEXT,
  reviewed INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS room_topics (
  room_id INTEGER PRIMARY KEY,
  topics_json TEXT NOT NULL,
  sample_size INTEGER NOT NULL,
  computed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ops_event (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,            -- tool | turn | throttle
  name TEXT NOT NULL,            -- tool name, or "chat" for turns
  room_id INTEGER,
  sender TEXT,
  ok INTEGER NOT NULL DEFAULT 1,
  latency_ms INTEGER,
  inbound_ms INTEGER,            -- KakaoTalk send time -> server receive (Iris delay)
  detail TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ops_event_created ON ops_event(created_at);

CREATE TABLE IF NOT EXISTS room_member (
  room_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,      -- KakaoTalk user_id (stable across renames)
  name TEXT NOT NULL,            -- current display name (the key used elsewhere)
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  PRIMARY KEY (room_id, user_id)
);

CREATE TABLE IF NOT EXISTS room_member_alias (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  old_name TEXT NOT NULL,
  new_name TEXT NOT NULL,
  changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_summary_cache (
  room_id INTEGER NOT NULL,
  date_label TEXT NOT NULL,
  query_key TEXT NOT NULL,
  summary_text TEXT NOT NULL,
  source_count INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (room_id, date_label, query_key)
);

-- Rooms that opted into a feature: maple_notice, maple_event, plan_detect.
CREATE TABLE IF NOT EXISTS room_feature (
  room_id INTEGER NOT NULL,
  feature TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (room_id, feature)
);

-- "삼성전자 7만 원 넘으면 알려줘", "비 오면 아침에 알려줘".
CREATE TABLE IF NOT EXISTS condition_alert (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id INTEGER NOT NULL,
  created_by TEXT NOT NULL,
  kind TEXT NOT NULL,              -- stock | rain
  target TEXT NOT NULL,            -- resolved stock symbol, or city
  label TEXT NOT NULL,             -- what the user called it
  comparison TEXT NOT NULL DEFAULT '',  -- >= | <= (stock)
  threshold REAL,
  check_hour INTEGER,              -- rain: KST hour to check
  repeat INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ACTIVE',  -- ACTIVE | FIRED | CANCELLED | EXPIRED
  last_checked_at TEXT,
  last_value REAL,
  fired_at TEXT,
  expires_at TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_condition_alert_status ON condition_alert(status, kind);

-- Split bills (receipt photo or a given total).
CREATE TABLE IF NOT EXISTS dutch_pay (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id INTEGER NOT NULL,
  title TEXT NOT NULL,
  total INTEGER NOT NULL,
  payer TEXT NOT NULL,
  members TEXT NOT NULL,           -- JSON list of names
  per_person INTEGER NOT NULL,
  paid TEXT NOT NULL DEFAULT '[]', -- JSON list of names who settled
  status TEXT NOT NULL DEFAULT 'OPEN',
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Personal Nexon API keys (encrypted) for account-only APIs such as the scheduler.
CREATE TABLE IF NOT EXISTS maple_api_key (
  user_key TEXT PRIMARY KEY,       -- "id:<kakao user_id>" or "name:<room>:<name>"
  display_name TEXT NOT NULL,
  key_enc TEXT NOT NULL,
  character_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_used_at TEXT                -- last !내보스; unused keys are deleted after KEY_RETENTION_DAYS
);

-- One-time links to the key registration page.
CREATE TABLE IF NOT EXISTS maple_key_link (
  token TEXT PRIMARY KEY,
  user_key TEXT NOT NULL,
  display_name TEXT NOT NULL,
  room_id INTEGER NOT NULL,
  expires_at TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  used_at TEXT
);

-- Notices and update posts shown on the public website (/notices).
CREATE TABLE IF NOT EXISTS site_notice (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  category TEXT NOT NULL,          -- 공지 | 업데이트
  title TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Best-preset combat power per character and day (guild ranking cache).
CREATE TABLE IF NOT EXISTS maple_power_cache (
  character_name TEXT NOT NULL,
  date TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (character_name, date)
);
-- What we've already recommended to whom, so the next "뭐 먹지" avoids
-- repeating an item/category the user just rejected (app/recommendation.py).
-- `user_key` follows app/user_identity.py's identity scheme (str(user_id), or
-- `sender` when no stable user_id is available) — never sender-only, since
-- nicknames in this room change daily.
CREATE TABLE IF NOT EXISTS recent_recommendation (
  room_id INTEGER NOT NULL,
  user_key TEXT NOT NULL,
  item TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recent_recommendation_lookup
  ON recent_recommendation(room_id, user_key, created_at);

-- Meso price samples from gamebit (app/services/meso_chart.py), naive KST.
CREATE TABLE IF NOT EXISTS meso_price (
  server TEXT NOT NULL,
  price INTEGER NOT NULL,
  at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_meso_price_server_at ON meso_price(server, at);
"""
        )
        # Migrations for pre-existing DBs (ADD COLUMN is a no-op error if present).
        for stmt in (
            "ALTER TABLE recurring_reminder ADD COLUMN dynamic INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE recurring_reminder ADD COLUMN days_of_week TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE ops_event ADD COLUMN inbound_ms INTEGER",
            "ALTER TABLE maple_api_key ADD COLUMN last_used_at TEXT",
            "ALTER TABLE llm_usage ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE bot_outbox ADD COLUMN image_url TEXT",
        ):
            try:
                conn.execute(stmt)
            except Exception:
                pass
