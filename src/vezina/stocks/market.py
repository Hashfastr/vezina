"""Stocks game rules (pure: no Discord or database I/O).

Price of a team: its standings points over the league average, shifted so the
lowest team is worth exactly 1 (so no price is ever below 1). The average
cancels out of that shift, so it equals `points - lowest points + 1`.

Every member starts with STARTING points of cash, and cash can run down to 0
(shares sold at a loss, bets lost: nothing tops it back up). Every day at
INCOME_AT Mountain time (INCOME_ZONE) every account gets DAILY_INCOME points
(`payday`, `paydays`; paid by stocks.store.pay_income). Net worth counts open
bets (vezina.parlays) at their stake (cost), so placing one doesn't drop a
member's worth.

A team's stock trades before its puck drop and once the standings count the
result (the team's standings games_played went past its count before the
game), not in between: intermissions included, as the score so far is known.
The lowest team (`floor_teams`, price 1) sets every price, so while one of
its games is closed, every team is (see cogs.stocks.Stocks.closed). Only
regular-season games close (`counted_by_standings`): the standings never
count preseason or playoff games. Prices come only from standings listing
every team (`complete_prices`). The count before a game is taken from the
standings seen before it ended (`note_pregame`); a game first seen after a
restart may already be counted while it still looks in progress, so
standings seen at most SNAPSHOT_TRUSTED before its puck drop are preferred
then.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from vezina.games.lifecycle import State
from vezina.nhl.models import FINAL_STATES, PRE_GAME_STATES, REGULAR_SEASON, PlayByPlay, StandingRow
from vezina.nhl.teams import TEAMS

if TYPE_CHECKING:
    from vezina.games.store import GameRow

STARTING = 100
DAILY_INCOME = 25  # points every account gets each day at INCOME_AT
INCOME_ZONE = ZoneInfo("America/Denver")  # Mountain time, daylight saving included
INCOME_AT = time(9)  # 9:00 in INCOME_ZONE
# Standings seen at most this long before a puck drop count the teams' games before
# it: no team plays two games that close together (see note_pregame).
SNAPSHOT_TRUSTED = timedelta(hours=6)


def prices(rows: Iterable[StandingRow]) -> dict[str, int]:
    """{team: price}: points over the league average, lowest team at 1."""
    rows = list(rows)
    if not rows:
        return {}
    lowest = min(r.points for r in rows)
    return {r.abbrev: r.points - lowest + 1 for r in rows}  # exact: no float average


def complete_prices(rows: list[StandingRow]) -> dict[str, int]:
    """`prices` of standings listing every team, else {}: with a team left
    out (a malformed row, see nhl.models.parse_standings) the lowest points, and
    so every price, could jump for one refresh."""
    price = prices(rows)
    return price if len(price) >= len(TEAMS) else {}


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


def payday(now: datetime) -> date:
    """The latest day (Mountain time) whose INCOME_AT has come by `now`."""
    local = now.astimezone(INCOME_ZONE)
    day = local.date()
    return day if local.time() >= INCOME_AT else day - timedelta(days=1)


def paydays(last_paid: date | None, now: datetime) -> list[date]:
    """The paydays due by `now` after `last_paid`, oldest first: the ones
    missed while the bot was offline are paid too. Never paid before: only
    the latest (no back pay from before the income existed)."""
    due = payday(now)
    if last_paid is None:
        return [due]
    return [last_paid + timedelta(days=n) for n in range(1, (due - last_paid).days + 1)]


@dataclass(frozen=True)
class GameNow:
    """What the market needs to know about a team's game that has started
    (puck-drop time passed)."""

    ended: bool  # the bot saw it end (final or archived after a final)
    counted: bool  # the standings include it (games_played went up since puck drop)
    pbp: PlayByPlay | None  # the live feed, when not yet seen ended


def closed_reason(game: GameNow) -> str | None:
    """Why a team's stock can't trade right now, or None when it can.

    Closed from puck drop (intermissions too) until the standings (and so the
    price) include the result: otherwise anyone watching the game could trade
    on a known score or result before the price moves.
    """
    if game.ended or (game.pbp is not None and game.pbp.state in FINAL_STATES):
        if not game.counted:
            return "the game just ended; trading reopens once the standings count it"
        return None
    if game.pbp is None or game.pbp.state in PRE_GAME_STATES or game.pbp.clock is None:
        return None  # puck not dropped yet
    return "the game is on; trading reopens once the standings count it"


def ended(row: GameRow) -> bool:
    """The bot saw the game end (an archived game without final_at may also
    have been postponed or missed while offline: see cogs.stocks.Stocks.closed)."""
    return row.final_at is not None or row.state == State.FINAL


def counted_by_standings(row: GameRow) -> bool:
    """A regular-season game (or one of unknown type: closing is the safe side);
    the standings never count preseason or playoff games."""
    return row.game_type is None or row.game_type == REGULAR_SEASON


def note_pregame(
    notes: Mapping[str, dict[str, int]],
    started: list[GameRow],
    snapshot: Mapping[str, int] | None,
    fresh: Mapping[str, int] | None = None,
    snapshot_at: datetime | None = None,
) -> dict[str, dict[str, int]]:
    """{game_id: {team: games_played before it}} for the `started` games
    (older entries are dropped). A game noted already keeps its counts; a new
    one takes them from the `fresh` standings while it is in progress (the
    standings don't count it yet), else from `snapshot`, the standings seen
    before (None: unknown, the game isn't noted).

    A game that ended and was counted while the bot was offline still looks in
    progress until the live loop marks it final, and `fresh` counts it already:
    noted from them, it would never look counted (closed for
    cogs.stocks.ENDED_WINDOW). So when the snapshot was seen (`snapshot_at`) at
    most SNAPSHOT_TRUSTED before its puck drop, each team's count is the lower
    of the two: the snapshot can't miss an earlier game of the team (none is
    that close), and the lower count also covers a new season (fresh counts
    restart from 0)."""
    out: dict[str, dict[str, int]] = {}
    for g in started:
        key = str(g.game_id)
        if key in notes:
            out[key] = notes[key]
            continue
        over = ended(g) or g.state == State.ARCHIVED
        source = snapshot
        if fresh is not None and not over:
            trusted = snapshot_at is not None and snapshot_at >= g.start_utc - SNAPSHOT_TRUSTED
            before = (snapshot or {}) if trusted else {}
            source = {team: min(count, before.get(team, count)) for team, count in fresh.items()}
        if source is not None and g.away in source and g.home in source:
            out[key] = {g.away: source[g.away], g.home: source[g.home]}
    return out
