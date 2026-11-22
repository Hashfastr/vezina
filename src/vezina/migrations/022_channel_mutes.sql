-- Single-channel mutes (e.g. members bumped to #skrum), lifted on expiry.
CREATE TABLE channel_mutes (
    channel_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, user_id)
);
