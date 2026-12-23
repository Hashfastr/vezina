-- Discord scheduled events for upcoming NHL games (vezina.games.event_store).
-- event_id is NULL once the event is gone; dismissed = 1 when a moderator
-- deleted or cancelled it by hand, so the bot doesn't put it back.
CREATE TABLE game_events (
    game_id     INTEGER PRIMARY KEY,
    event_id    INTEGER,
    start_utc   TEXT NOT NULL,
    fingerprint TEXT NOT NULL DEFAULT '',
    dismissed   INTEGER NOT NULL DEFAULT 0
);
