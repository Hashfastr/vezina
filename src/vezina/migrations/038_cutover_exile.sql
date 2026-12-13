-- Members kept in #exile (cogs.exile). Kept after they leave: the point is
-- that a rejoin lands in #exile again.
CREATE TABLE exiled_users (
    user_id  INTEGER PRIMARY KEY,
    reason   TEXT NOT NULL DEFAULT '',
    added_by INTEGER,
    added_at TEXT NOT NULL
);

-- /cutover map: an old channel that takes over a spec channel (its name).
CREATE TABLE cutover_map (
    channel_id INTEGER PRIMARY KEY,
    target     TEXT NOT NULL UNIQUE
);

-- Old channels /cutover moved to Legacy, with what they looked like before
-- (name, category, permission overwrites as JSON) for reference or a restore.
CREATE TABLE legacy_channels (
    channel_id INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    category   TEXT,
    overwrites TEXT NOT NULL,
    moved_at   TEXT NOT NULL
);
