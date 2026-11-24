"""Stocks game rules (pure: no Discord or database I/O).

Price of a team: its standings points over the league average, shifted so the
lowest team is worth exactly 1 (so no price is ever below 1). The average
cancels out of that shift, so it equals `points - lowest points + 1`.

Every member starts with STARTING points of cash and can never be worth less:
whenever cash + holdings fall below FLOOR, cash is topped up to make it FLOOR.

A team's stock trades at any time except while its puck is in play: before
puck drop, during intermissions, and once the standings count the result.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from vezina.nhl.models import FINAL_STATES, PlayByPlay, StandingRow

STARTING = 100
PREGAME_STATES = frozenset({"FUT", "PRE"})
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


def top_up(cash: int, holdings: Mapping[str, int], price: Mapping[str, int]) -> int:
    """Cash to add so the account is worth at least FLOOR (0 if it already is)."""
    return max(0, FLOOR - net_worth(cash, holdings, price))


@dataclass(frozen=True)
class GameNow:
    """What the market needs to know about a team's current game."""

    started: bool  # puck-drop time has passed
    final_at: datetime | None  # when the bot saw it end
    pbp: PlayByPlay | None  # the live feed, when started and not yet final


def closed_reason(game: GameNow | None, prices_at: datetime | None) -> str | None:
    """Why a team's stock can't trade right now, or None when it can.

    Closed while the puck is in play, and after the final until the standings
    (and so the price) include the result: otherwise anyone watching the game
    could trade on a known result before the price moves.
    """
    if game is None or not game.started:
        return None
    if game.final_at is not None or (game.pbp is not None and game.pbp.state in FINAL_STATES):
        if game.final_at is None or prices_at is None or prices_at <= game.final_at:
            return "the game just ended; trading reopens once the standings count it"
        return None
    if game.pbp is None or game.pbp.state in PREGAME_STATES:
        return None  # puck not dropped yet
    clock = game.pbp.clock
    if clock is None:
        return None  # puck not dropped yet
    if clock.in_intermission:
        return None
    return "the puck is in play; trading reopens at the next intermission"
