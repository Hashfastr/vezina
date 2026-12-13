-- #boarding (cogs.boarding). One row per post anyone reacted to: its
-- unique-reactor count is the history the boarding bar is computed from
-- (boarded rows left out). No user ids, so it is kept.
CREATE TABLE board_posts (
    message_id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    reactors   INTEGER NOT NULL DEFAULT 0,
    boarded_at TEXT,              -- set when claimed for (or posted to) #boarding
    header_id  INTEGER,           -- the #boarding messages, once posted
    copy_id    INTEGER
);
CREATE INDEX board_posts_history ON board_posts (boarded_at, reactors);

-- Who reacted with what, so a member adding several emojis counts once.
-- Only for recent posts: pruned past [boarding] max_age_days, and a departed
-- member's rows go with privacy.purge_departed.
CREATE TABLE board_reactions (
    message_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    emoji      TEXT NOT NULL,
    PRIMARY KEY (message_id, user_id, emoji)
);
