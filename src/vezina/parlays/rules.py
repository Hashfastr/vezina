"""Bet and parlay rules (pure: no Discord or database I/O).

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
would overpay. A same game parlay (vezina-nna) is the exception: 2 legs or
more on one game, at most one of them a game market (never the winner and
the total together) and one per player, never two players backed to score
the game's first goal (or its last): `same_game_error`. No odds source
prices such legs together, so the product of their odds is trimmed by
[parlays] same_game_factor once per leg beyond the first (the slip's
`same_game_factor_milli`, kept with the bet), and refused when that leaves
it at 1.00 or less.

A slip is lost as soon as any leg loses. Once every leg is graded it wins at
the product of its won legs' odds (push and void legs drop out at 1.00, so a
parlay reduced to one leg pays as a game or player bet); a same game parlay's are
trimmed again for the legs left, re-priced as DraftKings re-prices one, and
its win never pays less than the stake. When every leg pushed or was voided
the stake is refunded (status VOID).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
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
# the picks only one player can win, (market, side) -> the goal: a same game
# parlay never backs two players to score it
ONE_SCORER = {(FIRST_GOAL, YES): "first", (LAST_GOAL, YES): "last"}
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

# the kinds of bet (`slip_kind`), as every embed names them (vezina-l09)
GAME_BET = "Game bet"  # one leg: a game's winner, puck line or total
PLAYER_BET = "Player bet"  # one leg: a player prop
SAME_GAME_PARLAY = "Same game parlay"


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
    # a same game parlay's [parlays] same_game_factor in thousandths (850 = 0.85),
    # its odds trimmed by it once per leg beyond the first; None: one leg per game
    same_game_factor_milli: int | None = None


@dataclass(frozen=True)
class Limits:
    """[parlays] limits; 0 for max_stake means none."""

    max_legs: int
    max_open: int
    max_stake: int
    max_odds_age: timedelta

    @classmethod
    def of(cls, config: ParlaysConfig) -> Limits:
        return cls(
            max_legs=config.max_legs,
            max_open=config.max_open,
            max_stake=config.max_stake,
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


# a stat prop's market -> the PlayerLine field it is over or under
STAT_FIELDS = {
    GOALS: "goals",
    ASSISTS: "assists",
    POINTS: "points",
    SHOTS: "shots",
    BLOCKS: "blocks",
    PP_POINTS: "pp_points",
    SAVES: "saves",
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


def factor_milli(factor: float) -> int:
    """[parlays] same_game_factor in thousandths: 0.85 -> 850 (config checks it
    is a whole number of them, above 0 and at most 1)."""
    return int((Decimal(str(factor)) * MILLI).to_integral_value(rounding=ROUND_FLOOR))


def _trim(legs: int, same_game_factor_milli: int | None) -> tuple[int, int]:
    """(trim, scale): a slip's odds product is multiplied by trim / scale, a
    same game parlay's factor once per leg beyond the first, else 1."""
    if same_game_factor_milli is None or legs < 2:
        return 1, 1
    return same_game_factor_milli ** (legs - 1), MILLI ** (legs - 1)


def combined_odds(odds: Iterable[int], same_game_factor_milli: int | None = None) -> int:
    """The legs' odds multiplied (a same game parlay's trimmed, see `payout`),
    in odds_milli rounded down (display and the record; payouts use the exact
    product)."""
    odds = list(odds)
    if not odds:
        return MILLI
    trim, scale = _trim(len(odds), same_game_factor_milli)
    return prod(odds) * trim // (MILLI ** (len(odds) - 1) * scale)


def payout(
    stake: int, odds: Sequence[int], max_payout: int = 0, same_game_factor_milli: int | None = None
) -> int:
    """floor(stake x prod(odds) / 1000^n): what a win pays, stake included; a
    same game parlay's times its factor (thousandths) once per leg beyond the
    first, the exact product rounded down once. Never less than the stake
    (a same game parlay's trim could take it below): no odds (every leg
    pushed or void) is the stake back. `max_payout` (0 = none) caps it, never
    below the stake itself."""
    trim, scale = _trim(len(odds), same_game_factor_milli)
    paid = max(stake * prod(odds) * trim // (MILLI ** len(odds) * scale), stake)
    if max_payout:
        paid = min(paid, max(max_payout, stake))
    return paid


# ---- validation -------------------------------------------------------------


def slip_kind(selections: Sequence[Selection], same_game: bool = False) -> str:
    """The kind of a bet on `selections` (its legs' picks): one leg is a
    "Game bet" or a "Player bet" (a prop); more a "Same game parlay" or an
    "N-leg parlay"."""
    if len(selections) == 1:
        return PLAYER_BET if selections[0].is_prop else GAME_BET
    return SAME_GAME_PARLAY if same_game else f"{len(selections)}-leg parlay"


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


def payout_error(slip: Slip) -> str | None:
    """Refusal when the slip could pay more than PAYOUT_CEILING, else None. A
    same game parlay's odds count untrimmed: a void re-prices the legs left,
    which may then pay more than all of them did, never more than that. Any
    max_payout cap doesn't count either: the ceiling also keeps the bet's
    combined odds (odds_milli, at most 1000 x its payout) SQLite-safe."""
    if payout(slip.stake, [leg.odds_milli for leg in slip.legs]) > PAYOUT_CEILING:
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


def same_game_clash(taken: Iterable[Selection], selection: Selection) -> str | None:
    """Why `selection` can't join a same game parlay whose other picks are
    `taken` (the member-facing text), or None: it takes one game bet (winner,
    puck line or total), one bet per player, and one player backed to score
    the game's first goal (or its last), which only one can."""
    who = selection.player or f"player {selection.player_id}"
    for other in taken:
        if not (selection.is_prop or other.is_prop):
            return (
                "A same game parlay takes one game bet (winner, puck line or total); "
                "its other legs are player bets."
            )
        if selection.is_prop and other.is_prop and selection.player_id == other.player_id:
            return f"A same game parlay takes one bet per player: {who} is picked twice."
        goal = ONE_SCORER.get((selection.market, selection.side))
        if goal is not None and (other.market, other.side) == (selection.market, selection.side):
            first = other.player or f"player {other.player_id}"
            return (
                f"Only one player can score the game's {goal} goal: {first} and {who} are "
                "both picked to."
            )
    return None


def same_game_error(legs: Sequence[Leg]) -> str | None:
    """Why the legs can't make a same game parlay, or None: 2 legs or more,
    all on one game, none clashing with another (`same_game_clash`)."""
    if len(legs) < 2:
        return (
            "A same game parlay needs 2 legs or more on its game; one leg is a game or player bet."
        )
    first = legs[0]
    for n, leg in enumerate(legs):
        if leg.game_id != first.game_id:
            return (
                f"A same game parlay's legs are all on one game: {first.away} @ {first.home} "
                f"and {leg.away} @ {leg.home} are two."
            )
        clash = same_game_clash((other.selection for other in legs[:n]), leg.selection)
        if clash is not None:
            return clash
    return None


def same_game_odds_error(slip: Slip) -> str | None:
    """Refusal when a same game parlay's odds, trimmed, are 1.00 or less (a
    win would pay back no more than the stake), else None."""
    factor = slip.same_game_factor_milli
    if factor is None:
        return None
    odds = combined_odds((leg.odds_milli for leg in slip.legs), factor)
    if odds > MILLI:
        return None
    return (
        f"Trimmed for a same game parlay, these legs' odds come to {decimal_text(odds)}: "
        "a win would pay back no more than the stake. Take the shortest leg off or add "
        "a longer shot."
    )


def has_started(leg: Leg, now: datetime, game_states: Mapping[int, str]) -> bool:
    """Whether the leg's game has started: past its start, or no longer pre-game
    (FUT/PRE) in `game_states` (the NHL's gameState by game id; a game
    missing from it counts as started)."""
    return now >= leg.start or game_states.get(leg.game_id) not in PRE_GAME_STATES


def started_error(leg: Leg) -> str:
    """The refusal of a leg whose game `has_started`."""
    return f"{leg.away} @ {leg.home} has already started: bets close at puck drop."


def repeat_error(leg: Leg, first: Selection) -> str:
    """The refusal of a second leg on a game (`first` its first pick) in a
    slip that isn't a same game parlay."""
    hint = (
        "to combine them, make it a same game parlay in `/bet`"
        if first.is_prop or leg.selection.is_prop
        else "a game's bets move together, so they can't be combined"
    )
    return f"One leg per game: {leg.away} @ {leg.home} is picked twice ({hint})."


def leg_error(
    leg: Leg, *, now: datetime, game_states: Mapping[int, str], max_odds_age: timedelta
) -> str | None:
    """Why the leg can't be placed now (its pick, its game started, its odds
    too old), or None."""
    game = f"{leg.away} @ {leg.home}"
    if (error := selection_error(leg)) is not None:
        return error
    if has_started(leg, now, game_states):
        return started_error(leg)
    if now - leg.priced_at > max_odds_age:
        minutes = int((now - leg.priced_at).total_seconds() // 60)
        return f"The odds for {game} are {minutes} minutes old; get fresh odds and try again."
    return None


def leg_count_error(count: int, max_legs: int) -> str | None:
    """Why a slip of `count` legs is too long ([parlays] max_legs), or None."""
    if count > max_legs:
        return f"A slip can have at most {max_legs} legs; this one has {count}."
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

    `game_states` is each leg's NHL gameState ({game_id: state}); a leg whose
    game `has_started` refuses the whole slip. Odds older than
    `limits.max_odds_age` too. A same game parlay (`same_game_factor_milli`)
    takes its legs on one game (`same_game_error`), the others one per game.
    """
    legs = slip.legs
    if not legs:
        return "Pick at least one leg."
    if (error := leg_count_error(len(legs), limits.max_legs)) is not None:
        return error
    same_game = slip.same_game_factor_milli is not None
    if same_game and (error := same_game_error(legs)) is not None:
        return error
    firsts: dict[int, Selection] = {}  # each game's first pick
    for leg in legs:
        if leg.game_id in firsts and not same_game:
            return repeat_error(leg, firsts[leg.game_id])
        firsts.setdefault(leg.game_id, leg.selection)
        error = leg_error(leg, now=now, game_states=game_states, max_odds_age=limits.max_odds_age)
        if error is not None:
            return error
    if (error := same_game_odds_error(slip)) is not None:
        return error
    if slip.stake < 1:
        return "Stake at least 1 point."
    if limits.max_stake and slip.stake > limits.max_stake:
        return f"The most you can stake is {limits.max_stake} points."
    if (error := payout_error(slip)) is not None:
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
        stat: int = getattr(line, STAT_FIELDS[selection.market])
        margin = stat - selection.point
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
    stake: int,
    legs: Sequence[tuple[int, str | None]],
    max_payout: int = 0,
    same_game_factor_milli: int | None = None,
) -> tuple[str, int]:
    """(status, payout) from each leg's (odds_milli, grade or None if pending):
    (LOST, 0) once any leg lost, even with legs pending; (OPEN, 0) while any
    is pending; else (WON, payout of the won legs) or, with no leg won or a
    payout no more than the stake (a same game parlay re-priced below 1.00, a
    max_payout cap at the stake), (VOID, stake): the refund. A same game
    parlay's won legs are trimmed by its factor once per won leg beyond the
    first: its push and void legs drop out and the rest are re-priced (one
    left pays as a game or player bet)."""
    grades = [grade for _, grade in legs]
    if LOST in grades:
        return LOST, 0
    if None in grades:
        return OPEN, 0
    won = [odds for odds, grade in legs if grade == WON]
    paid = payout(stake, won, max_payout, same_game_factor_milli)
    if paid <= stake:  # no leg won, or the win pays only the stake back
        return VOID, stake
    return WON, paid
