-- Odds cache (vezina-dp1.3): its own SQLite file, disposable. Times are UTC
-- ISO-8601 strings; markets and sides as in vezina.parlays.rules.

-- one game as the odds source lists it; nhl_game_id once matched to the NHL schedule
CREATE TABLE odds_events (
    provider      TEXT    NOT NULL,
    event_id      TEXT    NOT NULL,
    away          TEXT    NOT NULL,  -- team abbrevs
    home          TEXT    NOT NULL,
    commence_time TEXT    NOT NULL,
    nhl_game_id   INTEGER,
    fetched_at    TEXT    NOT NULL,  -- last fetch that listed it
    PRIMARY KEY (provider, event_id)
);
CREATE INDEX odds_events_commence ON odds_events (commence_time);

-- the latest price per (event, market, outcome, bookmaker): a fetch replaces
-- its events' prices in the markets it asked for
CREATE TABLE odds_prices (
    provider    TEXT    NOT NULL,
    event_id    TEXT    NOT NULL,
    market      TEXT    NOT NULL,  -- moneyline | puckline | total
    outcome     TEXT    NOT NULL,  -- team abbrev, or over | under
    point       REAL,              -- the line; NULL for a moneyline
    odds_milli  INTEGER NOT NULL CHECK (odds_milli > 1000),
    bookmaker   TEXT    NOT NULL,
    last_update TEXT,              -- the provider's own timestamp, if sent
    fetched_at  TEXT    NOT NULL,
    PRIMARY KEY (provider, event_id, market, outcome, bookmaker),
    FOREIGN KEY (provider, event_id) REFERENCES odds_events (provider, event_id)
        ON DELETE CASCADE
);

-- the quota ledger: every call to the odds source, failed ones too
CREATE TABLE odds_fetches (
    id        INTEGER PRIMARY KEY,
    at        TEXT    NOT NULL,
    provider  TEXT    NOT NULL,
    endpoint  TEXT    NOT NULL,
    markets   TEXT    NOT NULL,  -- comma-separated
    cost      INTEGER,           -- the provider's usage headers; NULL when not sent
    used      INTEGER,
    remaining INTEGER,
    status    TEXT    NOT NULL   -- "ok", or what went wrong
);
CREATE INDEX odds_fetches_at ON odds_fetches (at);
