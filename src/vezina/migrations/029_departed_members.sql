-- When a member left, so their personal data can be purged after a while.
ALTER TABLE user_profile ADD COLUMN left_at TEXT;
