-- Parlays and straight bets paid from the stocks wallet (vezina-dp1.5). Money
-- in whole points, odds in integer thousandths (odds_milli); see
-- vezina.parlays.rules.

-- one bet: a single (one leg) or a parlay
CREATE TABLE parlays (
    id               INTEGER PRIMARY KEY,
    user_id          INTEGER NOT NULL,
    stake            INTEGER NOT NULL CHECK (stake >= 1),
    odds_milli       INTEGER NOT NULL,  -- combined at placement (rounded down)
    potential_payout INTEGER NOT NULL,  -- what winning every leg pays, stake included
    status           TEXT    NOT NULL DEFAULT 'open'
                     CHECK (status IN ('open', 'won', 'lost', 'void')),
    payout           INTEGER,           -- paid at settlement (0 when lost); NULL while open
    placed_at        TEXT    NOT NULL,
    settled_at       TEXT,
    message          TEXT,              -- "channel_id:message_id" of a public slip, else NULL
    void_reason      TEXT               -- a moderator's, when they voided it
);
CREATE INDEX parlays_user_status ON parlays (user_id, status);

-- a bet's legs with the price locked at placement (never read back from the odds cache)
CREATE TABLE parlay_legs (
    parlay_id   INTEGER NOT NULL REFERENCES parlays (id) ON DELETE CASCADE,
    leg_no      INTEGER NOT NULL,  -- 1..n
    nhl_game_id INTEGER NOT NULL,
    away        TEXT    NOT NULL,  -- team abbrevs
    home        TEXT    NOT NULL,
    provider    TEXT    NOT NULL,  -- the odds source and its event id
    event_id    TEXT    NOT NULL,
    market      TEXT    NOT NULL CHECK (market IN ('moneyline', 'puckline', 'total')),
    side        TEXT    NOT NULL,  -- team abbrev, or over | under
    point       REAL,              -- the line; NULL for a moneyline
    odds_milli  INTEGER NOT NULL CHECK (odds_milli > 1000),
    bookmaker   TEXT    NOT NULL,
    priced_at   TEXT    NOT NULL,  -- when the locked price was fetched
    start_utc   TEXT    NOT NULL,
    grade       TEXT CHECK (grade IN ('won', 'lost', 'push', 'void')),  -- NULL while pending
    graded_at   TEXT,
    void_reason TEXT,              -- a moderator's, when they voided the leg
    PRIMARY KEY (parlay_id, leg_no)
);
CREATE INDEX parlay_legs_ungraded ON parlay_legs (nhl_game_id) WHERE grade IS NULL;
