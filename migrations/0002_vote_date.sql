ALTER TABLE vote_history ADD COLUMN vote_date TEXT;
CREATE INDEX IF NOT EXISTS vote_history_vote_date ON vote_history(vote_date, chamber, vote_key);
