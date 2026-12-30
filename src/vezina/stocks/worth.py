"""A member's net worth over time (pure: no Discord or database I/O), for
/balance's chart (stocks.chart.render).

Worked backwards from the wallet now (cash, shares, open stakes), undoing each
`Change` after a moment to get the wallet then, so the chart always ends on the
net worth /balance shows, whatever the ledger missed long ago. The ledger
(stocks.store.changes_since): every trade (shares at a price), every cash
grant (stock_trades rows with team NULL: the daily income, old floor top-ups,
/debug give-points) and every bet placed (stake out, open) and settled
(payout in, no longer open). Shares are valued at each team's price then
(stock_prices); the last point uses the current prices.
"""

from __future__ import annotations

import bisect
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from vezina.stocks.market import net_worth

WINDOW = timedelta(days=14)


@dataclass(frozen=True)
class Change:
    """One ledger entry: what it did to the wallet at `at`."""

    at: datetime
    cash: int = 0
    team: str | None = None  # shares bought (+) or sold (-) of this team
    shares: int = 0
    open_stakes: int = 0


def _price_at(history: Sequence[tuple[datetime, int]], at: datetime) -> int:
    """The team's price at `at`: its last recorded price by then (its first
    one before that, 1 without any)."""
    if not history:
        return 1
    i = bisect.bisect_right([t for t, _ in history], at)
    return history[max(i - 1, 0)][1]


def worth_history(
    cash: int,
    holdings: Mapping[str, int],
    open_stakes: int,
    changes: Sequence[Change],
    prices: Mapping[str, Sequence[tuple[datetime, int]]],
    price_now: Mapping[str, int],
    start: datetime,
    now: datetime,
) -> list[tuple[datetime, int]]:
    """[(when, net worth)] from `start` to `now`, oldest first: a point at
    `start`, at every change and every price change in between, and at `now`,
    without the points that changed nothing."""
    times = {start, now}
    times.update(c.at for c in changes if start < c.at < now)
    times.update(at for history in prices.values() for at, _ in history if start < at < now)
    later = sorted(changes, key=lambda c: c.at, reverse=True)  # undone newest first
    held = dict(holdings)
    undone = 0
    points: list[tuple[datetime, int]] = []
    for at in sorted(times, reverse=True):
        while undone < len(later) and later[undone].at > at:
            change = later[undone]
            cash -= change.cash
            open_stakes -= change.open_stakes
            if change.team is not None:
                held[change.team] = held.get(change.team, 0) - change.shares
            undone += 1
        price = (
            price_now
            if at == now
            else {team: _price_at(prices.get(team, ()), at) for team, n in held.items() if n}
        )
        points.append((at, net_worth(cash, held, price, open_stakes)))
    points.reverse()
    # keep the first of each run of equal values (and always the last point)
    kept = [p for i, p in enumerate(points) if i == 0 or p[1] != points[i - 1][1]]
    if kept[-1] != points[-1]:
        kept.append(points[-1])
    return kept
