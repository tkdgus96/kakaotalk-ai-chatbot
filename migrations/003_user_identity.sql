-- Stable user identity (Iris json.user_id) + nickname history.
-- Documentation only: the running schema is created by init_schema() in
-- app/boss/db.py (memory_optout.user_id is added by app/services/memory_service.py).

CREATE TABLE IF NOT EXISTS user_alias (
  room_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  sender TEXT NOT NULL,
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  PRIMARY KEY (room_id, user_id, sender)
);
CREATE INDEX IF NOT EXISTS idx_user_alias_sender ON user_alias(room_id, sender);

-- Opt-out survives a nickname change once user_id is known.
ALTER TABLE memory_optout ADD COLUMN user_id INTEGER;
