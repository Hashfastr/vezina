-- Initial schema. Timestamps are ISO-8601 UTC strings; booleans are 0/1.

CREATE TABLE kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE user_profile (
    user_id      INTEGER PRIMARY KEY,
    team         TEXT,              -- NHL abbreviation, e.g. 'TOR'
    is_minor     INTEGER,
    gender       TEXT CHECK (gender IN ('male', 'female', 'unspecified')),
    onboarded_at TEXT
);

CREATE TABLE games (
    game_id          INTEGER PRIMARY KEY,
    away             TEXT NOT NULL,
    home             TEXT NOT NULL,
    start_utc        TEXT NOT NULL,
    state            TEXT NOT NULL DEFAULT 'scheduled',
    text_channel_id  INTEGER,
    voice_channel_id INTEGER,
    webhook_url      TEXT,
    last_sort_order  INTEGER NOT NULL DEFAULT -1,
    final_at         TEXT
);

CREATE TABLE team_gifs (
    team  TEXT NOT NULL,
    event TEXT NOT NULL,            -- goal, powerplay, win, ...
    url   TEXT NOT NULL,
    PRIMARY KEY (team, event)
);

CREATE TABLE gif_proposals (
    id                  INTEGER PRIMARY KEY,
    team                TEXT NOT NULL,
    event               TEXT NOT NULL,
    url                 TEXT NOT NULL,
    proposer_id         INTEGER NOT NULL,
    status              TEXT NOT NULL DEFAULT 'pending',
    approval_message_id INTEGER,
    created_at          TEXT NOT NULL
);

CREATE TABLE team_mods (
    team    TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (team, user_id)
);

CREATE TABLE nominations (
    id           INTEGER PRIMARY KEY,
    team         TEXT NOT NULL,
    nominee_id   INTEGER NOT NULL,
    nominator_id INTEGER NOT NULL,
    channel_id   INTEGER,
    message_id   INTEGER,
    closes_at    TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'open'
);

CREATE TABLE team_mutes (
    team       TEXT NOT NULL,
    user_id    INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (team, user_id)
);

CREATE TABLE feeds (
    id            INTEGER PRIMARY KEY,
    url           TEXT NOT NULL,
    channel_id    INTEGER NOT NULL,
    team          TEXT,             -- NULL for the general news feed
    etag          TEXT,
    last_modified TEXT,
    UNIQUE (url, channel_id)
);

CREATE TABLE feed_seen (
    feed_id  INTEGER NOT NULL REFERENCES feeds (id) ON DELETE CASCADE,
    entry_id TEXT NOT NULL,
    PRIMARY KEY (feed_id, entry_id)
);

CREATE TABLE archived_channels (
    channel_id  INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    reason      TEXT NOT NULL,
    archived_at TEXT NOT NULL
);

CREATE TABLE mod_reports (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    severity   TEXT NOT NULL,
    reason     TEXT NOT NULL,
    message_id INTEGER,
    status     TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL
);

CREATE TABLE gender_requests (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    requested  TEXT NOT NULL CHECK (requested IN ('male', 'female', 'unspecified')),
    message_id INTEGER,
    status     TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL
);
