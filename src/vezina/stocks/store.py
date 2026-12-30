"""Stocks game persistence: prices, accounts, holdings and trades.

The account's cash is also the parlays wallet (vezina.parlays.store): open
bets count in net worth at their stake. `pay_income` pays the daily income
(market.paydays) to every account.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime

from vezina.db import Database, utcnow
from vezina.parlays import store as parlays
from vezina.stocks import market, worth


class TradeError(Exception):
    """A trade the rules refuse; the message is shown to the member."""


@dataclass(frozen=True)
class Account:
    user_id: int
    cash: int
    holdings: dict[str, int] = field(default_factory=dict)
    open_stakes: int = 0  # points staked on open bets (vezina.parlays)

    def worth(self, price: Mapping[str, int]) -> int:
        return market.net_worth(self.cash, self.holdings, price, self.open_stakes)


# ---- prices -----------------------------------------------------------------


async def latest_prices(db: Database) -> dict[str, int]:
    rows = await db.fetchall(
        "SELECT p.team, p.price FROM stock_prices p JOIN "
        "(SELECT team, MAX(at) AS at FROM stock_prices GROUP BY team) last "
        "ON p.team = last.team AND p.at = last.at"
    )
    return {r["team"]: r["price"] for r in rows}


async def record_prices(db: Database, price: Mapping[str, int], at: datetime) -> list[str]:
    """Store each team's price if it changed; returns the teams that changed
    (or are new), sorted."""
    async with db.transaction():
        previous = await latest_prices(db)
        changed = sorted(t for t, p in price.items() if previous.get(t) != p)
        for team in changed:
            await db.execute(
                "INSERT OR REPLACE INTO stock_prices (team, at, price) VALUES (?, ?, ?)",
                (team, at.isoformat(), price[team]),
            )
    return changed


async def backfill(db: Database, days: Sequence[tuple[datetime, Mapping[str, int]]]) -> int:
    """Add past prices (`days`: (when, {team: price}), oldest first) ahead of the
    recorded history: per team, only points older than its first recorded price
    and only where the price changed. When the oldest recorded price equals the
    last backfilled one it was no change, so that row is dropped. Returns how
    many rows were added."""
    added = 0
    async with db.transaction():
        firsts = {
            r["team"]: (datetime.fromisoformat(r["at"]), r["price"])
            for r in await db.fetchall(
                "SELECT team, MIN(at) AS at, price FROM stock_prices GROUP BY team"
            )
        }
        teams = {t for _, price in days for t in price}
        for team in sorted(teams):
            first = firsts.get(team)
            previous: int | None = None
            for at, price in days:
                if team not in price or (first is not None and at >= first[0]):
                    continue
                if price[team] != previous:
                    await db.execute(
                        "INSERT OR REPLACE INTO stock_prices (team, at, price) VALUES (?, ?, ?)",
                        (team, at.isoformat(), price[team]),
                    )
                    added += 1
                    previous = price[team]
            if first is not None and previous == first[1]:
                await db.execute(
                    "DELETE FROM stock_prices WHERE team = ? AND at = ?",
                    (team, first[0].isoformat()),
                )
    return added


async def history(db: Database, team: str) -> list[tuple[datetime, int]]:
    rows = await db.fetchall(
        "SELECT at, price FROM stock_prices WHERE team = ? ORDER BY at", (team,)
    )
    return [(datetime.fromisoformat(r["at"]), r["price"]) for r in rows]


async def histories(db: Database) -> dict[str, list[tuple[datetime, int]]]:
    """Every team's price history ({team: [(at, price)], oldest first}), in one query."""
    out: dict[str, list[tuple[datetime, int]]] = {}
    for r in await db.fetchall("SELECT team, at, price FROM stock_prices ORDER BY team, at"):
        out.setdefault(r["team"], []).append((datetime.fromisoformat(r["at"]), r["price"]))
    return out


# ---- accounts ---------------------------------------------------------------


async def _load(db: Database, user_id: int) -> Account | None:
    row = await db.fetchone("SELECT cash FROM stock_accounts WHERE user_id = ?", (user_id,))
    if row is None:
        return None
    rows = await db.fetchall(
        "SELECT team, shares FROM stock_holdings WHERE user_id = ? ORDER BY team", (user_id,)
    )
    return Account(
        user_id,
        row["cash"],
        {r["team"]: r["shares"] for r in rows},
        await parlays.open_stakes(db, user_id),
    )


async def account(db: Database, user_id: int) -> Account:
    """The member's account (opened with STARTING cash on first use)."""
    async with db.transaction():
        await db.execute(
            "INSERT OR IGNORE INTO stock_accounts (user_id, cash, created_at) VALUES (?, ?, ?)",
            (user_id, market.STARTING, utcnow()),
        )
        acct = await _load(db, user_id)
    assert acct is not None
    return acct


async def adjust_cash(db: Database, user_id: int, amount: int) -> tuple[int, int]:
    """Add `amount` to the member's cash (negative takes away, never below 0;
    /debug give-points), the account opened first as by `account`. Returns
    (the change made, the cash now)."""
    await account(db, user_id)
    async with db.transaction():
        row = await db.fetchone("SELECT cash FROM stock_accounts WHERE user_id = ?", (user_id,))
        assert row is not None
        cash = max(0, row["cash"] + amount)
        await db.execute("UPDATE stock_accounts SET cash = ? WHERE user_id = ?", (cash, user_id))
        if cash != row["cash"]:
            await _log_cash(db, user_id, cash - row["cash"], utcnow())
    return cash - row["cash"], cash


async def _log_cash(db: Database, user_id: int, points: int, at: str) -> None:
    """Log cash given or taken outside a trade or bet (stock_trades, team NULL,
    shares 0, price = the points), so `history` can work the wallet back."""
    await db.execute(
        "INSERT INTO stock_trades (user_id, team, shares, price, at) VALUES (?, NULL, 0, ?, ?)",
        (user_id, points, at),
    )


_PRESENT = "user_id NOT IN (SELECT user_id FROM user_profile WHERE left_at IS NOT NULL)"


async def pay_income(db: Database, now: datetime) -> list[tuple[date, int]]:
    """Pay DAILY_INCOME to every account of a member still in the server for
    each payday due by `now` and not paid yet (market.paydays), each day in
    one transaction with its stock_income_days row, so it is paid once, and
    logged per member in stock_trades (`_log_cash`). Nobody is notified.
    Returns [(day, accounts paid)] for the days paid now."""
    row = await db.fetchone("SELECT MAX(day) AS day FROM stock_income_days")
    last = date.fromisoformat(row["day"]) if row and row["day"] else None
    paid: list[tuple[date, int]] = []
    for day in market.paydays(last, now):
        async with db.transaction():
            claimed = await db.execute_count(
                "INSERT OR IGNORE INTO stock_income_days (day, paid_at, amount, accounts) "
                "VALUES (?, ?, ?, 0)",
                (day.isoformat(), now.isoformat(), market.DAILY_INCOME),
            )
            if not claimed:
                continue
            accounts = await db.execute_count(
                f"UPDATE stock_accounts SET cash = cash + ? WHERE {_PRESENT}",
                (market.DAILY_INCOME,),
            )
            await db.execute(
                "INSERT INTO stock_trades (user_id, team, shares, price, at) "
                f"SELECT user_id, NULL, 0, ?, ? FROM stock_accounts WHERE {_PRESENT}",
                (market.DAILY_INCOME, now.isoformat()),
            )
            await db.execute(
                "UPDATE stock_income_days SET accounts = ? WHERE day = ?",
                (accounts, day.isoformat()),
            )
        paid.append((day, accounts))
    return paid


async def _accounts(db: Database) -> list[Account]:
    """Every account with its holdings and open stakes, in three queries;
    members who left the server (user_profile.left_at set) are left out."""
    present = f" WHERE {_PRESENT}"
    holdings: dict[int, dict[str, int]] = {}
    for r in await db.fetchall(f"SELECT user_id, team, shares FROM stock_holdings{present}"):
        holdings.setdefault(r["user_id"], {})[r["team"]] = r["shares"]
    stakes = await parlays.open_stakes_by_user(db)
    return [
        Account(
            r["user_id"], r["cash"], holdings.get(r["user_id"], {}), stakes.get(r["user_id"], 0)
        )
        for r in await db.fetchall(f"SELECT user_id, cash FROM stock_accounts{present}")
    ]


async def buy(
    db: Database, user_id: int, team: str, shares: int, price: Mapping[str, int]
) -> Account:
    if shares < 1:
        raise TradeError("Buy at least 1 share.")
    if team not in price:
        raise TradeError(f"{team} has no price yet.")
    cost = price[team] * shares
    acct = await account(db, user_id)
    async with db.transaction():
        paid = await db.execute_count(
            "UPDATE stock_accounts SET cash = cash - ? WHERE user_id = ? AND cash >= ?",
            (cost, user_id, cost),
        )
        if not paid:
            raise TradeError(
                f"{shares} {team} shares cost {cost} points; you have {acct.cash} in cash."
            )
        await db.execute(
            "INSERT INTO stock_holdings (user_id, team, shares) VALUES (?, ?, ?) "
            "ON CONFLICT (user_id, team) DO UPDATE SET shares = shares + excluded.shares",
            (user_id, team, shares),
        )
        await db.execute(
            "INSERT INTO stock_trades (user_id, team, shares, price, at) VALUES (?, ?, ?, ?, ?)",
            (user_id, team, shares, price[team], utcnow()),
        )
    return await account(db, user_id)


async def sell(
    db: Database, user_id: int, team: str, shares: int | None, price: Mapping[str, int]
) -> tuple[int, Account]:
    """Sell `shares` (all when None); returns (shares sold, account)."""
    if team not in price:
        raise TradeError(f"{team} has no price yet.")
    acct = await account(db, user_id)
    held = acct.holdings.get(team, 0)
    if not held:
        raise TradeError(f"You don't own any {team}.")
    count = held if shares is None else shares
    if count < 1:
        raise TradeError("Sell at least 1 share.")
    if count > held:
        raise TradeError(f"You only own {held} {team} shares.")
    async with db.transaction():
        left = await db.execute_count(
            "UPDATE stock_holdings SET shares = shares - ? "
            "WHERE user_id = ? AND team = ? AND shares > ?",
            (count, user_id, team, count),
        )
        if not left:
            gone = await db.execute_count(
                "DELETE FROM stock_holdings WHERE user_id = ? AND team = ? AND shares = ?",
                (user_id, team, count),
            )
            if not gone:
                raise TradeError("Your holdings just changed; try again.")
        await db.execute(
            "UPDATE stock_accounts SET cash = cash + ? WHERE user_id = ?",
            (price[team] * count, user_id),
        )
        await db.execute(
            "INSERT INTO stock_trades (user_id, team, shares, price, at) VALUES (?, ?, ?, ?, ?)",
            (user_id, team, -count, price[team], utcnow()),
        )
    return count, await account(db, user_id)


async def created_at(db: Database, user_id: int) -> datetime | None:
    row = await db.fetchone("SELECT created_at FROM stock_accounts WHERE user_id = ?", (user_id,))
    return datetime.fromisoformat(row["created_at"]) if row else None


async def changes_since(db: Database, user_id: int, since: datetime) -> list[worth.Change]:
    """The member's wallet ledger after `since` (stocks.worth): trades and
    cash grants (stock_trades), bets placed and settled (parlays)."""
    out: list[worth.Change] = []
    for r in await db.fetchall(
        "SELECT team, shares, price, at FROM stock_trades WHERE user_id = ?", (user_id,)
    ):
        at = datetime.fromisoformat(r["at"])
        if at <= since:
            continue
        if r["team"] is None:  # income, an old floor top-up, /debug give-points
            out.append(worth.Change(at, cash=r["price"]))
        else:
            cost = r["shares"] * r["price"]
            out.append(worth.Change(at, cash=-cost, team=r["team"], shares=r["shares"]))
    for r in await db.fetchall(
        "SELECT stake, payout, placed_at, settled_at FROM parlays WHERE user_id = ?", (user_id,)
    ):
        placed = datetime.fromisoformat(r["placed_at"])
        if placed > since:
            out.append(worth.Change(placed, cash=-r["stake"], open_stakes=r["stake"]))
        if r["settled_at"] and (settled := datetime.fromisoformat(r["settled_at"])) > since:
            payout = r["payout"] or 0
            out.append(worth.Change(settled, cash=payout, open_stakes=-r["stake"]))
    return out


async def leaderboard(
    db: Database, price: Mapping[str, int], limit: int = 10
) -> list[tuple[int, int]]:
    """[(user_id, net worth)] best first (open bets counted at cost), members
    who left the server left out."""
    worth = {a.user_id: a.worth(price) for a in await _accounts(db)}
    return sorted(worth.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
