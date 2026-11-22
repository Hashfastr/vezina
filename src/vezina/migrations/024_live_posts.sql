-- Posted goal / power-play messages keyed by a content fingerprint instead of
-- the NHL eventId: the NHL sometimes republishes a play under a new eventId and
-- sortOrder, which must edit the existing message, not post a duplicate.
DROP TABLE goal_posts;
CREATE TABLE live_posts (
    game_id     INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    message_id  INTEGER NOT NULL,
    signature   TEXT NOT NULL,
    gif_url     TEXT,
    PRIMARY KEY (game_id, fingerprint)
);
