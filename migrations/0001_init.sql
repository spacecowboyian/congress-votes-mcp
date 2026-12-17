CREATE TABLE IF NOT EXISTS live_snapshot (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  published_at TEXT NOT NULL,
  payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vote_history (
  vote_key TEXT PRIMARY KEY,
  updated_at TEXT NOT NULL,
  chamber TEXT NOT NULL,
  measure TEXT NOT NULL,
  description TEXT NOT NULL,
  payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS vote_history_updated ON vote_history(updated_at DESC);
CREATE INDEX IF NOT EXISTS vote_history_measure ON vote_history(measure);
