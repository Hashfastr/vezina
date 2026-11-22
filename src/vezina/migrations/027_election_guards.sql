-- Team-mod elections: when a member picked their current team (voters must have
-- held it before the nomination) and when a nomination was opened.
ALTER TABLE user_profile ADD COLUMN team_since TEXT;
ALTER TABLE nominations ADD COLUMN created_at TEXT;
