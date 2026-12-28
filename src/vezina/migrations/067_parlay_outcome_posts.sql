-- The outcome posts of public bets (vezina-b4q): when a bet whose slip was
-- posted (parlays.message) settles, a reply to the slip says how it went. The
-- row is added as the bet settles, in the same transaction (store.settle and
-- store.void), and posted_at set once the reply is sent, so a restart never
-- posts it twice. tries counts the failed sends; later sweeps try again until
-- the cog's limit. Bets settled before this migration have no row: never posted.
CREATE TABLE parlay_outcome_posts (
    parlay_id INTEGER PRIMARY KEY REFERENCES parlays (id) ON DELETE CASCADE,
    tries     INTEGER NOT NULL DEFAULT 0,  -- failed sends so far
    posted_at TEXT,                        -- NULL until sent
    message   TEXT                         -- the post's "channel_id:message_id"
);
