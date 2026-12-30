-- The stocks wallet's daily income (vezina-cn3, stocks.store.pay_income):
-- one row per payday paid, inserted in the same transaction as the payment,
-- so a day is paid once however often the loop runs or the bot restarts.
-- It replaces the floor top-up. Each member's payment is also logged in
-- stock_trades (team NULL, shares 0, price = the points), as top-ups were.
CREATE TABLE stock_income_days (
    day      TEXT PRIMARY KEY,  -- the payday, YYYY-MM-DD in Mountain time
    paid_at  TEXT NOT NULL,
    amount   INTEGER NOT NULL,  -- points paid to each account
    accounts INTEGER NOT NULL   -- how many accounts were paid
);
