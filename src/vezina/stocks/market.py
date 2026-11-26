"""Stocks game rules (pure: no Discord or database I/O).

Price of a team: its standings points over the league average, shifted so the
lowest team is worth exactly 1 (so no price is ever below 1). The average
cancels out of that shift, so it equals `points - lowest points + 1`.

Every member starts with STARTING points of cash. A member who holds no shares
and has less than FLOOR cash (they sold out at a loss) is topped back up to
FLOOR. Shares held are never covered: an account rides its stocks down and up
like anyone else's, so the top-up is a fresh start, not insurance.

A team's stock trades at any time except while its puck is in play: before
puck drop, during intermissions, and once the standings count the result (the
team's standings games_played went past its count before the game).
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
    average = sum(r.points for r in rows) / len(rows)
    over = {r.abbrev: r.points - average for r in rows}
    lowest = min(over.values())
    return {team: round(value - lowest) + 1 for team, value in over.items()}


def holdings_value(holdings: Mapping[str, int], price: Mapping[str, int]) -> int:
    return sum(shares * price.get(team, 1) for team, shares in holdings.items())


def net_worth(cash: int, holdings: Mapping[str, int], price: Mapping[str, int]) -> int:
    return cash + holdings_value(holdings, price)


def top_up(cash: int, holdings: Mapping[str, int]) -> int:
    """Cash to add to an account holding no shares so it has FLOOR cash; 0 while
    any shares are held (their value is the member's risk) or cash is enough."""
    if any(shares > 0 for shares in holdings.values()):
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

    Closed while the puck is in play, and after the final until the standings
    (and so the price) include the result: otherwise anyone watching the game
    could trade on a known result before the price moves.
    """
    if game is None:
        return None
    if game.ended or (game.pbp is not None and game.pbp.state in FINAL_STATES):
        if not game.counted:
            return "the game just ended; trading reopens once the standings count it"
        return None
    if game.pbp is None or game.pbp.state in PRE_GAME_STATES:
        return None  # puck not dropped yet
    clock = game.pbp.clock
    if clock is None:
        return None  # puck not dropped yet
    if clock.in_intermission:
        return None
    return "the puck is in play; trading reopens at the next intermission"
