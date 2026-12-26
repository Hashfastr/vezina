"""Stocks game rules (pure: no Discord or database I/O).

Price of a team: its standings points over the league average, shifted so the
lowest team is worth exactly 1 (so no price is ever below 1). The average
cancels out of that shift, so it equals `points - lowest points + 1`.

Every member starts with STARTING points of cash. A member who holds no shares
and no open bet (vezina.parlays) and has less than FLOOR cash (they sold out
at a loss, or a bet lost) is topped back up to FLOOR. Shares held and open
bets are never covered: an account rides its stocks down and up like anyone
else's, so the top-up is a fresh start, not insurance. Net worth counts open
bets at their stake (cost), so placing one doesn't drop a member's worth.

A team's stock trades before its puck drop and once the standings count the
result (the team's standings games_played went past its count before the
game), not in between: intermissions included, as the score so far is known.
The lowest team (`floor_teams`, price 1) sets every price, so while one of
its games is closed, every team is (see cogs.stocks.Stocks.closed).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from vezina.nhl.models import FINAL_STATES, PRE_GAME_STATES, PlayByPlay, StandingRow

STARTING = 100
FLOOR = 100


def prices(rows: Iterable[StandingRow]) -> dict[str, int]:
    """{team: price}: points over the league average, lowest team at 1."""
    rows = list(rows)
    if not rows:
        return {}
    lowest = min(r.points for r in rows)
    return {r.abbrev: r.points - lowest + 1 for r in rows}  # exact: no float average


def floor_teams(price: Mapping[str, int]) -> set[str]:
    """The teams tied for the lowest points (price 1): only their results move
    the shift, and so every other team's price (points never go down)."""
    return {team for team, p in price.items() if p == 1}


def holdings_value(holdings: Mapping[str, int], price: Mapping[str, int]) -> int:
    return sum(shares * price.get(team, 1) for team, shares in holdings.items())


def net_worth(
    cash: int, holdings: Mapping[str, int], price: Mapping[str, int], open_stakes: int = 0
) -> int:
    """Cash, shares at `price` and the stakes of open bets (at cost)."""
    return cash + holdings_value(holdings, price) + open_stakes


def top_up(cash: int, holdings: Mapping[str, int], open_stakes: int = 0) -> int:
    """Cash to add to an account holding no shares and no open bet so it has
    FLOOR cash; 0 while any shares are held or a bet is open (their value is
    the member's risk) or cash is enough."""
    if open_stakes > 0 or any(shares > 0 for shares in holdings.values()):
        return 0
    return max(0, FLOOR - cash)


@dataclass(frozen=True)
class GameNow:
    """What the market needs to know about a team's game that has started
    (puck-drop time passed)."""

    ended: bool  # the bot saw it end (final or archived after a final)
    counted: bool  # the standings include it (games_played went up since puck drop)
    pbp: PlayByPlay | None  # the live feed, when not yet seen ended


def closed_reason(game: GameNow | None) -> str | None:
    """Why a team's stock can't trade right now, or None when it can.

    Closed from puck drop (intermissions too) until the standings (and so the
    price) include the result: otherwise anyone watching the game could trade
    on a known score or result before the price moves.
    """
    if game is None:
        return None
    if game.ended or (game.pbp is not None and game.pbp.state in FINAL_STATES):
        if not game.counted:
            return "the game just ended; trading reopens once the standings count it"
        return None
    if game.pbp is None or game.pbp.state in PRE_GAME_STATES:
        return None  # puck not dropped yet
    if game.pbp.clock is None:
        return None  # puck not dropped yet
    return "the game is on; trading reopens once the standings count it"
