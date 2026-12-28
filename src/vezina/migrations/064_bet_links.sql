-- Bet links (vezina-ojs.2): a member's private link to the bet page, one per
-- /bet panel (vezina.web.links). Only the token's SHA-256 is stored, never the
-- token. A link to a slip not yet placed (parlay_id NULL) works until
-- expires_at ([web] link_hours); once its bet is placed it shows that bet
-- (expires_at NULL) until 30 days after the bet settles.
CREATE TABLE bet_links (
    token_hash TEXT    PRIMARY KEY,  -- hex SHA-256 of the link's token
    user_id    INTEGER NOT NULL,
    slip       TEXT,                 -- the draft (JSON: offer keys, stake, public); NULL: none
    parlay_id  INTEGER REFERENCES parlays (id) ON DELETE CASCADE,  -- NULL until placed
    created_at TEXT    NOT NULL,
    expires_at TEXT,                 -- a draft's end; NULL once placed
    revoked    INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1)),
    CHECK ((parlay_id IS NULL) = (expires_at IS NOT NULL))
);
CREATE INDEX bet_links_parlay ON bet_links (parlay_id) WHERE parlay_id IS NOT NULL;
CREATE INDEX bet_links_expires ON bet_links (expires_at) WHERE expires_at IS NOT NULL;
