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

The cog (vezina.cogs.parlays) writes the grades and settles the bets with
vezina.parlays.store, both idempotent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from vezina.nhl.models import FINAL_STATES
from vezina.parlays.rules import VOID, FinalScore, Leg, grade_leg

log = logging.getLogger(__name__)

SCHEDULE_OK = "OK"


@dataclass(frozen=True)
class GameResult:
    game_id: int
    state: str  # gameState
    schedule_state: str  # gameScheduleState: anything but OK = postponed/cancelled
    score: FinalScore | None  # once final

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
    return GameResult(game_id, state, landing.get("gameScheduleState") or SCHEDULE_OK, score)


def leg_verdict(
    leg: Leg, result: GameResult | None, now: datetime, void_after: timedelta
) -> tuple[str, str | None] | None:
    """(grade, why it is void) once the leg's game decides it, else None; the
    reason is None unless the grade is VOID. `result` None: the NHL no longer
    has the game."""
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
        try:
            return grade_leg(leg.selection, score), None
        except ValueError:  # a pick placement validation should have refused
            log.exception("can't grade %s on game %s: voiding it", leg.selection, leg.game_id)
            return VOID, "the pick can't be graded"
    if now - leg.start >= void_after:
        return VOID, "not final in time" if result is not None else "no such NHL game"
    return None


def leg_grade(
    leg: Leg, result: GameResult | None, now: datetime, void_after: timedelta
) -> str | None:
    """The leg's grade (rules GRADES) once its game decides it, else None."""
    verdict = leg_verdict(leg, result, now, void_after)
    return verdict[0] if verdict is not None else None
