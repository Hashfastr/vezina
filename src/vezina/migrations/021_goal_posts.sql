-- Posted goal messages, so a goal the NHL updates later (assists added) is
-- edited in place instead of reposted. Keyed by the play's stable eventId.
CREATE TABLE goal_posts (
    game_id    INTEGER NOT NULL,
    event_id   INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    signature  TEXT NOT NULL,
    gif_url    TEXT,
    PRIMARY KEY (game_id, event_id)
);
