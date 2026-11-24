-- Stocks game: fake points traded on team stocks (vezina-efb.112).

-- price history; a row is added only when a team's price changes
CREATE TABLE stock_prices (
    team  TEXT    NOT NULL,
    at    TEXT    NOT NULL,
    price INTEGER NOT NULL CHECK (price >= 1),
    PRIMARY KEY (team, at)
);

CREATE TABLE stock_accounts (
    user_id    INTEGER PRIMARY KEY,
    cash       INTEGER NOT NULL CHECK (cash >= 0),
    created_at TEXT    NOT NULL
);

CREATE TABLE stock_holdings (
    user_id INTEGER NOT NULL,
    team    TEXT    NOT NULL,
    shares  INTEGER NOT NULL CHECK (shares > 0),
    PRIMARY KEY (user_id, team)
);

-- every buy (+shares) and sell (-shares), and floor top-ups (shares 0)
CREATE TABLE stock_trades (
    id      INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    team    TEXT,
    shares  INTEGER NOT NULL,
    price   INTEGER NOT NULL,
    at      TEXT    NOT NULL
);
CREATE INDEX stock_trades_user ON stock_trades (user_id);
