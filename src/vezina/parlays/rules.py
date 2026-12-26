"""Parlay and straight-bet rules (pure: no Discord or database I/O).

Odds are integers: decimal odds in thousandths (`odds_milli`, 1.909 -> 1909),
rounded down when converted, so no payout is ever rounded up in the member's
favour. A slip's payout is floor(stake x prod(odds_milli) / 1000^n), computed
on the exact product (the combined odds shown are that product rounded down
to thousandths, for display only). The payout includes the stake.

Legs are graded on the final score, overtime and shootout included (the NHL
credits the shootout winner one goal, as sportsbooks grade it):

- moneyline: the side's team won.
- puck line: the side's goals plus the point against the opponent's goals;
  exactly level (a whole-number line) is a push.
- total: both teams' goals over or under the point; exactly on it is a push.

Player props (vezina-bra) are graded on the NHL's official player stats
(`GameStats`): overtime counts, the shootout never (a shootout goal is no
goal for the shooter, a shootout save no save), as sportsbooks grade them:

- goals, assists, points, shots (on goal), blocks (blocked shots), pp_points
  (power-play goals and assists), saves (a goalie's): the player's stat over
  or under the point; exactly on a whole-number line is a push.
- anytime_goal, first_goal, last_goal: YES when the player scored at all, the
  game's first goal or its last one (empty-net and penalty-shot goals count;
  a game scoreless until the shootout has no first or last scorer); NO when
  not.
- A player who didn't play (not in the lineup, or no time on ice) voids the
  leg; so does a saves bet on a goalie who didn't start (a starter pulled
  mid-game is graded on the saves he made).

A slip takes one leg per game, props included: a game's legs move together
(a player's goals, his points, his team's win), so multiplying their odds
would overpay; sportsbooks price such same-game parlays separately.

A slip is lost as soon as any leg loses. Once every leg is graded it wins at
the product of its won legs' odds (push and void legs drop out at 1.00, so a
parlay reduced to one leg pays as a straight bet); when every leg pushed or
was voided the stake is refunded (status VOID).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from math import prod

from vezina.config import ParlaysConfig
from vezina.nhl.models import PRE_GAME_STATES

MILLI = 1000  # odds_milli per 1.00 of decimal odds
# the most a slip may pay: far below SQLite's 64-bit integers (2**63 - 1), so
# a huge uncapped parlay can't overflow the payout column or the member's cash
PAYOUT_CEILING = 10**15

# markets
MONEYLINE = "moneyline"
PUCKLINE = "puckline"
TOTAL = "total"
MARKETS = (MONEYLINE, PUCKLINE, TOTAL)
# a total's sides (moneyline and puck line sides are team abbrevs)
OVER = "over"
UNDER = "under"

# player props: OVER/UNDER a point of the player's stat in the game
GOALS = "goals"
ASSISTS = "assists"
POINTS = "points"
SHOTS = "shots"  # shots on goal
BLOCKS = "blocks"  # blocked shots
PP_POINTS = "pp_points"  # power-play goals and assists
SAVES = "saves"  # a goalie's
STAT_MARKETS = (GOALS, ASSISTS, POINTS, SHOTS, BLOCKS, PP_POINTS, SAVES)
# ... or YES/NO on the player scoring: at all, the game's first goal, its last
ANYTIME_GOAL = "anytime_goal"
FIRST_GOAL = "first_goal"
LAST_GOAL = "last_goal"
SCORER_MARKETS = (ANYTIME_GOAL, FIRST_GOAL, LAST_GOAL)
PROP_MARKETS = STAT_MARKETS + SCORER_MARKETS
YES = "yes"
NO = "no"
MAX_PROP_POINT = 100  # a prop's line is a whole or half number in (0, 100]

# leg grades (None while pending)
WON = "won"
LOST = "lost"
PUSH = "push"
VOID = "void"
GRADES = (WON, LOST, PUSH, VOID)

# slip (parlays.status) states: OPEN, WON, LOST, or VOID (stake refunded)
OPEN = "open"
STATUSES = (OPEN, WON, LOST, VOID)


# ---- models -----------------------------------------------------------------


@dataclass(frozen=True)
class Selection:
    """What a leg backs: `side` is a team abbrev (moneyline, puck line),
    OVER/UNDER (total, a stat prop) or YES/NO (a scorer prop); `point` is the
    line (puck line, total, stat prop), else None. A player prop names its
    player by NHL id; the name is only shown (two selections differing in it
    alone are the same pick)."""

    market: str
    side: str
    point: float | None = None
    player_id: int | None = None  # a player prop's NHL player id, else None
    player: str = field(default="", compare=False)  # its name as shown

    @property
    def is_prop(self) -> bool:
        return self.market in PROP_MARKETS


@dataclass(frozen=True)
class Leg:
    """One leg as locked at placement: the game, the pick and its price."""

    game_id: int  # NHL game id
    away: str  # team abbrevs
    home: str
    start: datetime  # scheduled start (the earlier of the provider's and the NHL's)
    selection: Selection
    odds_milli: int
    bookmaker: str
    priced_at: datetime  # when the price was fetched (its freshness)
    provider: str  # the odds source and its event id, for the record
    event_id: str


@dataclass(frozen=True)
class Slip:
    legs: tuple[Leg, ...]
    stake: int


@dataclass(frozen=True)
class Limits:
    """[parlays] limits; 0 for max_stake / max_payout means none."""

    max_legs: int
    max_open: int
    max_stake: int
    max_payout: int
    max_odds_age: timedelta

    @classmethod
    def of(cls, config: ParlaysConfig) -> Limits:
        return cls(
            max_legs=config.max_legs,
            max_open=config.max_open,
            max_stake=config.max_stake,
            max_payout=config.max_payout,
            max_odds_age=timedelta(minutes=config.bet_max_age_minutes),
        )


@dataclass(frozen=True)
class FinalScore:
    away: str
    home: str
    away_goals: int  # overtime and shootout included
    home_goals: int


@dataclass(frozen=True)
class PlayerLine:
    """A player's official line in a finished game: overtime included, the
    shootout never."""

    played: bool  # dressed and on the ice (time on ice over 0:00)
    goalie: bool = False
    started: bool = False  # a goalie in net at the start
    goals: int = 0
    assists: int = 0
    points: int = 0
    shots: int = 0  # on goal
    blocks: int = 0  # blocked shots
    pp_points: int = 0  # power-play goals and assists
    saves: int = 0


@dataclass(frozen=True)
class GameStats:
    """What a finished game's player props are graded on."""

    lines: Mapping[int, PlayerLine]  # by NHL player id: everyone who dressed
    first_scorer: int | None  # of the first and last goals before any shootout
    last_scorer: int | None  # (None: no such goal)


# a stat prop's market -> the stat it is over or under
STATS: dict[str, Callable[[PlayerLine], int]] = {
    GOALS: lambda line: line.goals,
    ASSISTS: lambda line: line.assists,
    POINTS: lambda line: line.points,
    SHOTS: lambda line: line.shots,
    BLOCKS: lambda line: line.blocks,
    PP_POINTS: lambda line: line.pp_points,
    SAVES: lambda line: line.saves,
}


# ---- odds math --------------------------------------------------------------


def american_to_milli(american: int) -> int:
    """American odds -> odds_milli, rounded down: -110 -> 1909, -150 -> 1666,
    +150 -> 2500. Values between -100 and +100 don't exist."""
    if -100 < american < 100:
        raise ValueError(f"American odds must be at most -100 or at least +100, got {american}")
    if american > 0:
        return MILLI + american * MILLI // 100
    return MILLI + 100 * MILLI // -american


def decimal_to_milli(odds: str | float | Decimal) -> int:
    """Decimal odds (as the provider sends them) -> odds_milli, rounded down;
    read through str() so a float like 1.91 isn't 1909.999..."""
    milli = int((Decimal(str(odds)) * MILLI).to_integral_value(rounding=ROUND_FLOOR))
    if milli <= MILLI:
        raise ValueError(f"decimal odds must be over 1.00, got {odds}")
    return milli


def decimal_text(odds_milli: int) -> str:
    """odds_milli as decimal odds for display: 1909 -> "1.909", 2500 -> "2.50"."""
    text = f"{odds_milli // MILLI}.{odds_milli % MILLI:03d}"
    return text[:-1] if text.endswith("0") else text


def american_text(odds_milli: int) -> str:
    """odds_milli as American odds for display, to the nearest whole number:
    1909 -> "-110", 1666 -> "-150", 2500 -> "+150", 2000 -> "+100"."""
    profit = odds_milli - MILLI  # per 1000 staked
    if profit <= 0:
        raise ValueError(f"odds must be over 1.00, got {odds_milli}")
    if profit >= MILLI:
        return f"+{(profit + 5) // 10}"
    return f"-{(100 * MILLI + profit // 2) // profit}"


def combined_odds(odds: Iterable[int]) -> int:
    """The legs' odds multiplied, in odds_milli rounded down (display and the
    record; payouts use the exact product, see `payout`)."""
    odds = list(odds)
    return prod(odds) // MILLI ** (len(odds) - 1) if odds else MILLI


def payout(stake: int, odds: Sequence[int], max_payout: int = 0) -> int:
    """floor(stake x prod(odds) / 1000^n): what a win pays, stake included.
    No odds (every leg pushed or void) is the stake back. `max_payout` (0 =
    none) caps it, never below the stake itself."""
    paid = stake * prod(odds) // MILLI ** len(odds)
    if max_payout:
        paid = min(paid, max(max_payout, stake))
    return paid


# ---- validation -------------------------------------------------------------


def slip_kind(legs: int) -> str:
    """ "Single" for a straight bet, else "N-leg parlay"."""
    return "Single" if legs == 1 else f"{legs}-leg parlay"


def prop_point_ok(point: float | None) -> bool:
    """Whether `point` can be a stat prop's line: a whole or half number in
    (0, MAX_PROP_POINT]."""
    return point is not None and 0 < point <= MAX_PROP_POINT and (point * 2).is_integer()


def prop_error(selection: Selection, game: str) -> str | None:
    """Why a player prop isn't a valid pick, or None."""
    if selection.player_id is None or selection.player_id < 1:
        return f"A player bet on {game} needs its player."
    who = selection.player or f"player {selection.player_id}"
    if selection.market in STAT_MARKETS:
        if selection.side not in (OVER, UNDER):
            return f"{selection.side} isn't a side of {who}'s {selection.market} in {game}."
        if not prop_point_ok(selection.point):
            return f"{who}'s {selection.market} in {game} needs a line like 0.5 or 2.5."
        return None
    if selection.side not in (YES, NO):
        return f"{selection.side} isn't a side of {who}'s {selection.market} in {game}."
    if selection.point is not None:
        return f"{who}'s {selection.market} in {game} takes no line."
    return None


def selection_error(leg: Leg) -> str | None:
    """Why a leg's pick isn't a valid bet on its game, or None."""
    sel, game = leg.selection, f"{leg.away} @ {leg.home}"
    if sel.is_prop:
        error = prop_error(sel, game)
        return error or (None if leg.odds_milli > MILLI else f"No valid odds for {game}.")
    if sel.market not in MARKETS:
        return f"Unknown market {sel.market!r} for {game}."
    if sel.player_id is not None:
        return f"The {sel.market} for {game} isn't a player bet."
    sides = (OVER, UNDER) if sel.market == TOTAL else (leg.away, leg.home)
    if sel.side not in sides:
        return f"{sel.side} isn't a side of the {sel.market} for {game}."
    if (sel.point is None) != (sel.market == MONEYLINE):
        needs = "no" if sel.market == MONEYLINE else "a"
        return f"The {sel.market} for {game} takes {needs} line."
    if leg.odds_milli <= MILLI:
        return f"No valid odds for {game}."
    return None


def payout_error(slip: Slip, max_payout: int = 0) -> str | None:
    """Refusal when the slip could pay more than PAYOUT_CEILING, else None."""
    if payout(slip.stake, [leg.odds_milli for leg in slip.legs], max_payout) > PAYOUT_CEILING:
        return (
            f"This slip could pay more than {PAYOUT_CEILING:,} points, the most a bet "
            "can pay; lower the stake or drop a leg."
        )
    return None


def cash_error(stake: int, cash: int) -> str | None:
    """Refusal when the stake is more than the member's cash, else None."""
    if stake > cash:
        return f"You have {cash} points in cash; stake at most that."
    return None


def open_limit_error(open_count: int, max_open: int) -> str | None:
    """Refusal when the member already has `max_open` bets open, else None."""
    if open_count >= max_open:
        return (
            f"You already have {open_count} open bets (the most is {max_open}); "
            "wait for one to settle."
        )
    return None


def slip_error(
    slip: Slip,
    *,
    now: datetime,
    cash: int,
    open_count: int,
    game_states: Mapping[int, str],
    limits: Limits,
) -> str | None:
    """Why the slip can't be placed now (the member-facing text), or None.

    `game_states` is each leg's NHL gameState ({game_id: state}); a game
    missing from it, past its start or no longer pre-game (FUT/PRE) has started:
    the whole slip is refused. Odds older than `limits.max_odds_age` too.
    """
    legs = slip.legs
    if not legs:
        return "Pick at least one leg."
    if len(legs) > limits.max_legs:
        return f"A slip can have at most {limits.max_legs} legs; this one has {len(legs)}."
    seen: set[int] = set()
    for leg in legs:
        game = f"{leg.away} @ {leg.home}"
        if leg.game_id in seen:
            return (
                f"One leg per game: {game} is picked twice (a game's bets move together, "
                "so they can't be combined)."
            )
        seen.add(leg.game_id)
        if (error := selection_error(leg)) is not None:
            return error
        if now >= leg.start or game_states.get(leg.game_id) not in PRE_GAME_STATES:
            return f"{game} has already started: bets close at puck drop."
        if now - leg.priced_at > limits.max_odds_age:
            minutes = int((now - leg.priced_at).total_seconds() // 60)
            return f"The odds for {game} are {minutes} minutes old; get fresh odds and try again."
    if slip.stake < 1:
        return "Stake at least 1 point."
    if limits.max_stake and slip.stake > limits.max_stake:
        return f"The most you can stake is {limits.max_stake} points."
    if (error := payout_error(slip, limits.max_payout)) is not None:
        return error
    return cash_error(slip.stake, cash) or open_limit_error(open_count, limits.max_open)


# ---- grading ----------------------------------------------------------------


def grade_leg(selection: Selection, score: FinalScore) -> str:
    """WON, LOST or PUSH for a pick on a game that ended with `score`."""
    if selection.is_prop:
        raise ValueError(f"a player prop is graded on player stats: {selection}")
    if selection.market == TOTAL:
        if selection.point is None or selection.side not in (OVER, UNDER):
            raise ValueError(f"not a total pick: {selection}")
        margin = score.away_goals + score.home_goals - selection.point
        if selection.side == UNDER:
            margin = -margin
    else:
        if selection.side == score.away:
            own, other = score.away_goals, score.home_goals
        elif selection.side == score.home:
            own, other = score.home_goals, score.away_goals
        else:
            raise ValueError(f"{selection.side} didn't play {score.away} @ {score.home}")
        if selection.market == MONEYLINE:
            margin = own - other
        elif selection.market == PUCKLINE and selection.point is not None:
            margin = own + selection.point - other
        else:
            raise ValueError(f"not a valid pick: {selection}")
    return WON if margin > 0 else LOST if margin < 0 else PUSH


def grade_prop(selection: Selection, stats: GameStats) -> tuple[str, str | None]:
    """(grade, why it is void) of a player prop on a finished game: VOID when
    the player didn't play (or a saves bet's goalie didn't start), else WON,
    LOST or PUSH. Raises ValueError for a pick that isn't a valid prop."""
    if not selection.is_prop or selection.player_id is None:
        raise ValueError(f"not a player prop: {selection}")
    line = stats.lines.get(selection.player_id)
    if line is None or not line.played:
        return VOID, "the player didn't play"
    if selection.market in STAT_MARKETS:
        if selection.side not in (OVER, UNDER) or selection.point is None:
            raise ValueError(f"not a stat prop pick: {selection}")
        if selection.market == SAVES and not (line.goalie and line.started):
            return VOID, "the goalie didn't start"
        margin = STATS[selection.market](line) - selection.point
        if selection.side == UNDER:
            margin = -margin
        return (WON if margin > 0 else LOST if margin < 0 else PUSH), None
    if selection.side not in (YES, NO):
        raise ValueError(f"not a scorer prop pick: {selection}")
    if selection.market == ANYTIME_GOAL:
        scored = line.goals > 0
    elif selection.market == FIRST_GOAL:
        scored = stats.first_scorer == selection.player_id
    else:
        scored = stats.last_scorer == selection.player_id
    return (WON if scored == (selection.side == YES) else LOST), None


def slip_result(
    stake: int, legs: Sequence[tuple[int, str | None]], max_payout: int = 0
) -> tuple[str, int]:
    """(status, payout) from each leg's (odds_milli, grade or None if pending):
    (LOST, 0) once any leg lost, even with legs pending; (OPEN, 0) while any
    is pending; else (WON, payout of the won legs) or, with no leg won, (VOID,
    stake): the refund."""
    grades = [grade for _, grade in legs]
    if LOST in grades:
        return LOST, 0
    if None in grades:
        return OPEN, 0
    won = [odds for odds, grade in legs if grade == WON]
    if not won:
        return VOID, stake
    return WON, payout(stake, won, max_payout)
