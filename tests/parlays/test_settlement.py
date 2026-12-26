from datetime import UTC, datetime, timedelta

import pytest

from vezina.parlays.rules import (
    LOST,
    MONEYLINE,
    OVER,
    PUCKLINE,
    PUSH,
    TOTAL,
    UNDER,
    VOID,
    WON,
    FinalScore,
    Leg,
    Selection,
)
from vezina.parlays.settlement import GameResult, game_result, leg_grade, leg_verdict

START = datetime(2026, 11, 27, 21, tzinfo=UTC)
VOID_AFTER = timedelta(hours=48)


def leg(selection: Selection, away: str = "COL", home: str = "MIN") -> Leg:
    return Leg(
        game_id=2026020408,
        away=away,
        home=home,
        start=START,
        selection=selection,
        odds_milli=1909,
        bookmaker="draftkings",
        priced_at=START - timedelta(hours=1),
        provider="nhl",
        event_id="2026020408",
    )


def test_the_nhl_final_score_counts_the_shootout_goal(nhl_fixture):
    """Recorded landing of a game tied 3-3 and won by COL in the shootout: the
    NHL's final score is 4-3, so totals and puck lines grade as books do."""
    landing = nhl_fixture("landing_shootout")
    assert landing["periodDescriptor"]["periodType"] == "SO"
    result = game_result(landing)
    assert result == GameResult(2026020408, "OFF", "OK", FinalScore("COL", "MIN", 4, 3))
    later = START + timedelta(hours=3)
    grades = {
        Selection(MONEYLINE, "COL"): WON,
        Selection(MONEYLINE, "MIN"): LOST,
        Selection(TOTAL, OVER, 6.5): WON,  # 7 goals with the shootout's
        Selection(TOTAL, UNDER, 6.5): LOST,
        Selection(TOTAL, OVER, 7.0): PUSH,
        Selection(PUCKLINE, "COL", -1.5): LOST,
        Selection(PUCKLINE, "MIN", 1.5): WON,
    }
    for selection, grade in grades.items():
        assert leg_grade(leg(selection), result, later, VOID_AFTER) == grade, selection


def test_a_regulation_final(nhl_fixture):
    result = game_result(nhl_fixture("landing_final"))
    assert result.score == FinalScore("EDM", "CAR", 4, 7)
    car = leg(Selection(MONEYLINE, "CAR"), "EDM", "CAR")
    assert leg_grade(car, result, START, VOID_AFTER) == WON


def test_a_game_not_started_or_live_stays_pending_until_void_after(nhl_fixture):
    result = game_result(nhl_fixture("landing_pre"))
    assert result.score is None
    pick = leg(Selection(MONEYLINE, "CAR"), "CAR", "NYR")
    assert leg_grade(pick, result, START + timedelta(hours=47), VOID_AFTER) is None
    assert leg_grade(pick, result, START + VOID_AFTER, VOID_AFTER) == VOID
    assert leg_grade(pick, None, START + timedelta(hours=1), VOID_AFTER) is None  # 404
    assert leg_grade(pick, None, START + VOID_AFTER, VOID_AFTER) == VOID


@pytest.mark.parametrize("schedule_state", ["PPD", "CNCL", "SUSP"])
def test_postponed_or_cancelled_voids_at_once(nhl_fixture, schedule_state):
    landing = {**nhl_fixture("landing_pre"), "gameScheduleState": schedule_state}
    result = game_result(landing)
    assert result.called_off
    pick = leg(Selection(MONEYLINE, "CAR"), "CAR", "NYR")
    assert leg_grade(pick, result, START, VOID_AFTER) == VOID


def test_a_leg_on_other_teams_is_voided_not_graded(nhl_fixture):
    result = game_result(nhl_fixture("landing_shootout"))
    wrong = leg(Selection(MONEYLINE, "TOR"), "BOS", "TOR")
    assert leg_grade(wrong, result, START, VOID_AFTER) == VOID
    bad_pick = leg(Selection(PUCKLINE, "COL"))  # no line: rules can't grade it
    assert leg_grade(bad_pick, result, START, VOID_AFTER) == VOID


def test_each_automatic_void_says_why(nhl_fixture):
    final = game_result(nhl_fixture("landing_shootout"))
    pre = game_result(nhl_fixture("landing_pre"))
    called_off = game_result({**nhl_fixture("landing_pre"), "gameScheduleState": "PPD"})
    car = leg(Selection(MONEYLINE, "CAR"), "CAR", "NYR")
    late = START + VOID_AFTER
    assert leg_verdict(car, called_off, START, VOID_AFTER) == (VOID, "postponed or cancelled")
    assert leg_verdict(car, pre, late, VOID_AFTER) == (VOID, "not final in time")
    assert leg_verdict(car, None, late, VOID_AFTER) == (VOID, "no such NHL game")
    wrong = leg(Selection(MONEYLINE, "TOR"), "BOS", "TOR")
    assert leg_verdict(wrong, final, START, VOID_AFTER) == (
        VOID,
        "the game's teams don't match the leg",
    )
    bad_pick = leg(Selection(PUCKLINE, "COL"))
    assert leg_verdict(bad_pick, final, START, VOID_AFTER) == (VOID, "the pick can't be graded")
    assert leg_verdict(leg(Selection(MONEYLINE, "COL")), final, START, VOID_AFTER) == (WON, None)


def test_unreadable_landings_raise():
    with pytest.raises(KeyError):
        game_result({"id": 1})
    with pytest.raises(ValueError):
        game_result({"id": "1", "gameState": "OFF", "awayTeam": {}, "homeTeam": {}})
    live = game_result(
        {"id": 1, "gameState": "OFF", "awayTeam": {"abbrev": "A"}, "homeTeam": {"abbrev": "B"}}
    )
    assert live.score is None  # final without scores: not graded yet
