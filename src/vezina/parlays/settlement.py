"""Grading legs from the NHL's results (pure; vezina-dp1.6).

A leg's game is read from the NHL gamecenter landing (bot.nhl.landing):
gameState, gameScheduleState and both teams' scores. The NHL's final score
already counts the shootout winner's goal (a 3-3 game won in the shootout
ends 4-3: tests/fixtures/nhl/landing_shootout.json), which is how sportsbooks
grade it, so the score is used as is.

- gameScheduleState not OK (postponed, cancelled): the leg is void.
- gameState FINAL/OFF: graded by vezina.parlays.rules.grade_leg.
- not final [parlays] void_after_hours after the leg's scheduled start (or
  the NHL has no such game any more): void.
- otherwise pending: graded on a later pass.

A player prop (vezina-bra) waits for the stats to be official: the game's
gameState OFF, or PROPS_FINAL_WAIT after its start if it stays FINAL, so a
scoring change made right after the game counts; one made after the leg is
graded doesn't (a graded leg is never regraded). It is graded on `GameStats`
(`game_stats`): the boxscore's player lines (goals, assists, points, shots on
goal, blocked shots, a goalie's saves and whether he started; overtime in,
the shootout out) and the landing's scoring summary (`goals`: power-play
points from the NHL's own strength of each goal, the first and last scorers;
the shootout's deciding "goal" left out). Stats the NHL doesn't have, or that
are unreadable, are tried again on a later pass, and void the leg
void_after_hours after its start; a boxscore the cog can't fetch right now
never voids it (the leg isn't graded that pass, like a game leg).

The cog (vezina.cogs.parlays) writes the grades and settles the bets with
vezina.parlays.store, both idempotent.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from vezina.nhl.models import FINAL_STATES
from vezina.parlays.rules import (
    VOID,
    FinalScore,
    GameStats,
    Leg,
    PlayerLine,
    grade_leg,
    grade_prop,
)

log = logging.getLogger(__name__)

SCHEDULE_OK = "OK"
OFFICIAL = "OFF"  # gameState once the NHL has made the game's stats official
# a game still FINAL this long after its start grades its props anyway
PROPS_FINAL_WAIT = timedelta(hours=6)
SHOOTOUT = "SO"  # a period's periodType
POWER_PLAY = "pp"  # a goal's strength (ev, pp, sh)


@dataclass(frozen=True)
class Goal:
    """A goal of the landing's scoring summary (never a shootout's)."""

    period: int
    time: str  # "mm:ss" into the period
    scorer: int  # NHL player ids
    assists: tuple[int, ...]
    strength: str  # ev, pp or sh


@dataclass(frozen=True)
class GameResult:
    game_id: int
    state: str  # gameState
    schedule_state: str  # gameScheduleState: anything but OK = postponed/cancelled
    score: FinalScore | None  # once final
    # the goals before any shootout, in order; None: no readable scoring summary
    goals: tuple[Goal, ...] | None = None

    @property
    def called_off(self) -> bool:
        return self.schedule_state != SCHEDULE_OK


def _score(team: Any) -> int | None:
    score = team.get("score") if isinstance(team, dict) else None
    return score if isinstance(score, int) and not isinstance(score, bool) else None


def game_result(landing: dict[str, Any]) -> GameResult:
    """A landing (or boxscore) response as a GameResult; raises KeyError or
    ValueError when it lacks the game's id, state or teams."""
    game_id, state = landing["id"], landing["gameState"]
    if not isinstance(game_id, int) or not isinstance(state, str):
        raise ValueError(f"unreadable game: id {game_id!r}, state {state!r}")
    away, home = landing["awayTeam"], landing["homeTeam"]
    score = None
    away_goals, home_goals = _score(away), _score(home)
    if state in FINAL_STATES and away_goals is not None and home_goals is not None:
        score = FinalScore(away["abbrev"], home["abbrev"], away_goals, home_goals)
    schedule_state = landing.get("gameScheduleState") or SCHEDULE_OK
    return GameResult(game_id, state, schedule_state, score, scoring_goals(landing))


def _player_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"not a player id: {value!r}")
    return value


def scoring_goals(landing: dict[str, Any]) -> tuple[Goal, ...] | None:
    """The landing's scoring summary (summary.scoring: periods of goals) as
    the goals before any shootout, in order; None when it is missing or
    unreadable."""
    summary = landing.get("summary")
    periods = summary.get("scoring") if isinstance(summary, dict) else None
    if not isinstance(periods, list):
        return None
    goals: list[Goal] = []
    try:
        for period in periods:
            descriptor = period["periodDescriptor"]
            if descriptor.get("periodType") == SHOOTOUT:
                continue  # its "goal" is the shootout winner's, no player's goal
            number = descriptor["number"]
            for raw in period["goals"]:
                time = raw["timeInPeriod"]
                if not isinstance(number, int) or not isinstance(time, str):
                    raise ValueError(f"unreadable goal time: {number!r} {time!r}")
                goals.append(
                    Goal(
                        number,
                        time,
                        _player_id(raw["playerId"]),
                        tuple(_player_id(a["playerId"]) for a in raw.get("assists") or ()),
                        str(raw.get("strength") or ""),
                    )
                )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        log.warning("unreadable scoring summary in game %s: %r", landing.get("id"), exc)
        return None
    return tuple(sorted(goals, key=lambda g: (g.period, g.time)))


def _count(raw: dict[str, Any], key: str) -> int:
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{key} isn't a count: {value!r}")
    return value


def _on_ice(raw: dict[str, Any]) -> bool:
    """Whether the player's time on ice ("mm:ss") is over 0:00."""
    minutes, seconds = str(raw["toi"]).split(":")
    return int(minutes) * 60 + int(seconds) > 0


def game_stats(boxscore: dict[str, Any], goals: Sequence[Goal]) -> GameStats:
    """A final game's GameStats: every dressed player's line from the boxscore
    (playerByGameStats), power-play points and the first and last scorers from
    `goals` (scoring_goals). Raises KeyError, TypeError or ValueError when the
    boxscore can't be read: a leg is never graded on a guessed stat."""
    power_play: Counter[int] = Counter()
    for goal in goals:
        if goal.strength == POWER_PLAY:
            power_play.update({goal.scorer, *goal.assists})
    lines: dict[int, PlayerLine] = {}
    for side in ("awayTeam", "homeTeam"):
        team = boxscore["playerByGameStats"][side]
        for raw in [*team["forwards"], *team["defense"]]:
            player = _player_id(raw["playerId"])
            lines[player] = PlayerLine(
                played=_on_ice(raw),
                goals=_count(raw, "goals"),
                assists=_count(raw, "assists"),
                points=_count(raw, "points"),
                shots=_count(raw, "sog"),
                blocks=_count(raw, "blockedShots"),
                pp_points=power_play[player],
            )
        for raw in team["goalies"]:
            player = _player_id(raw["playerId"])
            lines[player] = PlayerLine(
                played=_on_ice(raw),
                goalie=True,
                started=raw.get("starter") is True,
                pp_points=power_play[player],
                saves=_count(raw, "saves"),
            )
    if not lines:
        raise ValueError("no players in the boxscore")
    return GameStats(
        lines,
        goals[0].scorer if goals else None,
        goals[-1].scorer if goals else None,
    )


def props_ready(result: GameResult, start: datetime, now: datetime) -> bool:
    """Whether a final game's player stats are official enough to grade props
    on: the NHL marked the game OFF, or it is PROPS_FINAL_WAIT past its start."""
    return result.score is not None and (
        result.state == OFFICIAL or now - start >= PROPS_FINAL_WAIT
    )


def leg_verdict(
    leg: Leg,
    result: GameResult | None,
    now: datetime,
    void_after: timedelta,
    stats: GameStats | None = None,
) -> tuple[str, str | None] | None:
    """(grade, why it is void) once the leg's game decides it, else None; the
    reason is None unless the grade is VOID. `result` None: the NHL no longer
    has the game. `stats`: the game's player stats, for a player prop (None:
    not read, or unreadable)."""
    if result is not None and result.called_off:
        return VOID, "postponed or cancelled"
    if result is not None and result.score is not None:
        score = result.score
        if {score.away, score.home} != {leg.away, leg.home}:
            log.error(
                "game %s is %s @ %s, but a leg on it says %s @ %s: voiding it",
                leg.game_id,
                score.away,
                score.home,
                leg.away,
                leg.home,
            )
            return VOID, "the game's teams don't match the leg"
        if leg.selection.is_prop:
            return prop_verdict(leg, result, now, void_after, stats)
        try:
            return grade_leg(leg.selection, score), None
        except ValueError:  # a pick placement validation should have refused
            log.exception("can't grade %s on game %s: voiding it", leg.selection, leg.game_id)
            return VOID, "the pick can't be graded"
    if now - leg.start >= void_after:
        return VOID, "not final in time" if result is not None else "no such NHL game"
    return None


def prop_verdict(
    leg: Leg,
    result: GameResult,
    now: datetime,
    void_after: timedelta,
    stats: GameStats | None,
) -> tuple[str, str | None] | None:
    """`leg_verdict` of a player prop on a final game: pending until its
    stats are official (props_ready) and read; unread stats void it
    void_after after its start."""
    if not props_ready(result, leg.start, now):
        return None
    if stats is None:
        if now - leg.start >= void_after:
            return VOID, "the player stats were unavailable"
        return None
    try:
        return grade_prop(leg.selection, stats)
    except ValueError:  # a pick placement validation should have refused
        log.exception("can't grade %s on game %s: voiding it", leg.selection, leg.game_id)
        return VOID, "the pick can't be graded"


def leg_grade(
    leg: Leg,
    result: GameResult | None,
    now: datetime,
    void_after: timedelta,
    stats: GameStats | None = None,
) -> str | None:
    """The leg's grade (rules GRADES) once its game decides it, else None."""
    verdict = leg_verdict(leg, result, now, void_after, stats)
    return verdict[0] if verdict is not None else None
