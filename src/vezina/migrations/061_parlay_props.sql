-- Player prop legs (vezina-bra): a leg may back a player's stat or goal, named
-- by NHL player id, with the player's name as shown. SQLite can't change a
-- CHECK in place, so parlay_legs is copied into a new table with the prop
-- markets allowed (vezina.parlays.rules PROP_MARKETS); every bet and leg is
-- kept as it is.
CREATE TABLE parlay_legs_new (
    parlay_id   INTEGER NOT NULL REFERENCES parlays (id) ON DELETE CASCADE,
    leg_no      INTEGER NOT NULL,  -- 1..n
    nhl_game_id INTEGER NOT NULL,
    away        TEXT    NOT NULL,  -- team abbrevs
    home        TEXT    NOT NULL,
    provider    TEXT    NOT NULL,  -- the odds source and its event id
    event_id    TEXT    NOT NULL,
    market      TEXT    NOT NULL CHECK (market IN (
        'moneyline', 'puckline', 'total',
        'goals', 'assists', 'points', 'shots', 'blocks', 'pp_points', 'saves',
        'anytime_goal', 'first_goal', 'last_goal'
    )),
    side        TEXT    NOT NULL,  -- team abbrev, over | under, or yes | no
    point       REAL,              -- the line; NULL for a moneyline or a yes | no
    player_id   INTEGER,           -- a player prop's NHL player id; NULL for a game market
    player      TEXT,              -- ... and the player's name as shown
    odds_milli  INTEGER NOT NULL CHECK (odds_milli > 1000),
    bookmaker   TEXT    NOT NULL,
    priced_at   TEXT    NOT NULL,  -- when the locked price was fetched
    start_utc   TEXT    NOT NULL,
    grade       TEXT CHECK (grade IN ('won', 'lost', 'push', 'void')),  -- NULL while pending
    graded_at   TEXT,
    void_reason TEXT,              -- a moderator's, when they voided the leg
    PRIMARY KEY (parlay_id, leg_no),
    CHECK ((player_id IS NULL) = (market IN ('moneyline', 'puckline', 'total')))
);
INSERT INTO parlay_legs_new (
    parlay_id, leg_no, nhl_game_id, away, home, provider, event_id, market, side, point,
    odds_milli, bookmaker, priced_at, start_utc, grade, graded_at, void_reason
)
SELECT
    parlay_id, leg_no, nhl_game_id, away, home, provider, event_id, market, side, point,
    odds_milli, bookmaker, priced_at, start_utc, grade, graded_at, void_reason
FROM parlay_legs;
DROP TABLE parlay_legs;
ALTER TABLE parlay_legs_new RENAME TO parlay_legs;
CREATE INDEX parlay_legs_ungraded ON parlay_legs (nhl_game_id) WHERE grade IS NULL;
