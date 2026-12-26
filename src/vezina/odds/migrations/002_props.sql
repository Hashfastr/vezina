-- Player props (vezina-bra): fetched one game at a time from The Odds API
-- (vezina.odds.the_odds_api), players matched to NHL ids. Disposable like the
-- rest of the cache.

-- what each call was for: "lines" (the game markets), "props" (one event's
-- player props) or "events" (the provider's event list, free)
ALTER TABLE odds_fetches ADD COLUMN kind TEXT NOT NULL DEFAULT 'lines';
ALTER TABLE odds_fetches ADD COLUMN event_id TEXT;  -- a props call's event
CREATE INDEX odds_fetches_kind ON odds_fetches (kind, event_id, at);

-- the latest props per (event, market, player, outcome, point, bookmaker): a
-- props call replaces its event's props in the markets it asked for
CREATE TABLE odds_props (
    provider    TEXT    NOT NULL,
    event_id    TEXT    NOT NULL,
    market      TEXT    NOT NULL,  -- a vezina.parlays.rules PROP_MARKETS
    player_id   INTEGER NOT NULL,  -- NHL player id
    player      TEXT    NOT NULL,  -- the NHL's name for the player
    outcome     TEXT    NOT NULL,  -- over | under | yes | no
    point       REAL,              -- the line; NULL for yes | no
    odds_milli  INTEGER NOT NULL CHECK (odds_milli > 1000),
    bookmaker   TEXT    NOT NULL,
    last_update TEXT,              -- the provider's own timestamp, if sent
    fetched_at  TEXT    NOT NULL,
    FOREIGN KEY (provider, event_id) REFERENCES odds_events (provider, event_id)
        ON DELETE CASCADE
);
CREATE UNIQUE INDEX odds_props_pick
    ON odds_props (provider, event_id, market, player_id, outcome, IFNULL(point, -1), bookmaker);
