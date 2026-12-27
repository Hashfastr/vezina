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
    PlayerLine,
    Selection,
)
from vezina.parlays.settlement import (
    PROPS_FINAL_WAIT,
    GameResult,
    game_result,
    game_stats,
    leg_verdict,
    props_ready,
)

START = datetime(2026, 11, 27, 21, tzinfo=UTC)
VOID_AFTER = timedelta(hours=48)


def leg_grade(leg: Leg, result: GameResult | None, now: datetime, void_after: timedelta):
    """`leg_verdict`'s grade once the leg's game decides it, else None."""
    verdict = leg_verdict(leg, result, now, void_after)
    return verdict[0] if verdict is not None else None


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
    assert (result.game_id, result.state, result.schedule_state, result.score) == (
        2026020408,
        "OFF",
        "OK",
        FinalScore("COL", "MIN", 4, 3),
    )
    # the shootout's deciding "goal" is no player's: 3 + 3 goals before it
    assert result.goals is not None and len(result.goals) == 6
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


# ---- player props (vezina-bra) ------------------------------------------------
# Recorded NHL responses (trimmed): 2026020595 TOR 3 @ DET 6 (a power-play goal,
# two empty-net goals), 2026020590 STL 2 @ TBL 1 (shootout; TBL's starter
# pulled for an extra attacker), 2026020598 LAK 9 @ MIN 3 (MIN's starter
# relieved), 2026020594 MTL 3 @ CBJ 4 (overtime).

ROSLOVIC, MATTHEWS, KASPER, COMPHER, DACH, RAYMOND = (
    8478458,
    8479318,
    8483464,
    8477456,
    8481523,
    8482078,
)
BOBROVSKY, STOLARZ = 8475683, 8476932  # TOR's starter and its backup (0:00)


def props_game(nhl_fixture, tag: str):
    """(result, stats) of a recorded game: landing_props_<tag>, boxscore_props_<tag>."""
    result = game_result(nhl_fixture(f"landing_props_{tag}"))
    assert result.goals is not None
    return result, game_stats(nhl_fixture(f"boxscore_props_{tag}"), result.goals)


def prop(market: str, side: str, player: int, point: float | None = None, **kw) -> Leg:
    away, home = kw.pop("teams", ("TOR", "DET"))
    return leg(Selection(market, side, point, player, "P. Layer"), away, home)


def test_scoring_summary_goals_in_order(nhl_fixture):
    result, stats = props_game(nhl_fixture, "reg")
    goals = result.goals or ()
    assert [g.scorer for g in goals] == [
        ROSLOVIC,
        DACH,
        8481607,
        KASPER,
        8477429,
        MATTHEWS,
        8475166,
        8479337,
        RAYMOND,
    ]
    power_play = [g for g in goals if g.strength == "pp"]
    assert [(g.scorer, g.assists) for g in power_play] == [(KASPER, (COMPHER, DACH))]
    # the last goal is an empty-netter: it counts
    assert (stats.first_scorer, stats.last_scorer) == (ROSLOVIC, RAYMOND)


def test_boxscore_lines(nhl_fixture):
    _, stats = props_game(nhl_fixture, "reg")
    assert len(stats.lines) == 40  # 18 skaters and 2 goalies a side
    assert stats.lines[MATTHEWS] == PlayerLine(
        played=True, goals=1, assists=1, points=2, shots=5, blocks=0, pp_points=0
    )
    # power-play points: the scorer and both assists of the PP goal
    assert [stats.lines[p].pp_points for p in (KASPER, COMPHER, DACH)] == [1, 1, 1]
    assert stats.lines[BOBROVSKY] == PlayerLine(played=True, goalie=True, started=True, saves=26)
    assert stats.lines[STOLARZ] == PlayerLine(played=False, goalie=True)


def test_landing_and_play_by_play_agree_on_the_goals(nhl_fixture):
    """Settlement reads the landing's scoring summary rather than the far
    bigger play-by-play: the same goals, in the same order; the shootout's
    deciding goal (period 5, SO) is the only one left out."""
    for tag in ("reg", "so"):
        result = game_result(nhl_fixture(f"landing_props_{tag}"))
        pbp = nhl_fixture(f"pbp_props_{tag}")
        scored = [
            (p["periodDescriptor"]["number"], p["timeInPeriod"], p["details"]["scoringPlayerId"])
            for p in pbp["plays"]
            if p["typeDescKey"] == "goal" and p["periodDescriptor"]["periodType"] != "SO"
        ]
        assert [(g.period, g.time, g.scorer) for g in result.goals or ()] == scored


def test_the_shootout_counts_for_no_player(nhl_fixture):
    result, stats = props_game(nhl_fixture, "so")
    assert result.score == FinalScore("STL", "TBL", 2, 1)  # the shootout goal is STL's 2nd
    mcmichael, suter, guentzel = 8481580, 8480459, 8477404
    assert (stats.first_scorer, stats.last_scorer) == (suter, guentzel)
    assert stats.lines[mcmichael].goals == 0  # he scored the deciding shootout goal
    later = START + timedelta(hours=3)
    teams = ("STL", "TBL")
    anytime = prop("anytime_goal", "yes", mcmichael, teams=teams)
    last = prop("last_goal", "yes", guentzel, teams=teams)
    assert leg_verdict(anytime, result, later, VOID_AFTER, stats) == (LOST, None)
    assert leg_verdict(last, result, later, VOID_AFTER, stats) == (WON, None)
    # Vasilevskiy was pulled for an extra attacker: he started, his 31 saves count
    vasilevskiy = prop("saves", OVER, 8476883, 30.5, teams=teams)
    assert leg_verdict(vasilevskiy, result, later, VOID_AFTER, stats) == (WON, None)


def test_a_relief_goalie_voids_saves_but_the_pulled_starter_is_graded(nhl_fixture):
    result, stats = props_game(nhl_fixture, "relief")
    wallstedt, gustavsson = 8482661, 8479406
    later = START + timedelta(hours=3)
    teams = ("LAK", "MIN")
    started = prop("saves", UNDER, wallstedt, 24.5, teams=teams)  # pulled after 12 saves
    relieved = prop("saves", OVER, gustavsson, 2.5, teams=teams)
    assert leg_verdict(started, result, later, VOID_AFTER, stats) == (WON, None)
    assert leg_verdict(relieved, result, later, VOID_AFTER, stats) == (
        VOID,
        "the goalie didn't start",
    )


def test_an_overtime_goal_is_the_last_goal(nhl_fixture):
    result, stats = props_game(nhl_fixture, "ot")
    coyle = 8475745
    assert result.goals and result.goals[-1].period == 4
    assert stats.last_scorer == coyle
    later = START + timedelta(hours=3)
    last = prop("last_goal", "yes", coyle, teams=("MTL", "CBJ"))
    assert leg_verdict(last, result, later, VOID_AFTER, stats) == (WON, None)


def test_props_wait_for_official_stats(nhl_fixture):
    """FINAL isn't enough: a prop grades once the NHL marks the game OFF, or
    PROPS_FINAL_WAIT after its start if it stays FINAL (scoring changes made
    right after the game count)."""
    landing = nhl_fixture("landing_props_reg")
    official, stats = props_game(nhl_fixture, "reg")
    final = game_result({**landing, "gameState": "FINAL"})
    points = prop("points", OVER, MATTHEWS, 1.5)
    soon = START + timedelta(hours=3)
    assert props_ready(official, START, soon) and not props_ready(final, START, soon)
    assert leg_verdict(points, final, soon, VOID_AFTER, stats) is None
    assert leg_verdict(points, official, soon, VOID_AFTER, stats) == (WON, None)
    waited = START + PROPS_FINAL_WAIT
    assert leg_verdict(points, final, waited, VOID_AFTER, stats) == (WON, None)
    # a game markets' leg doesn't wait
    det = leg(Selection(MONEYLINE, "DET"), "TOR", "DET")
    assert leg_verdict(det, final, soon, VOID_AFTER) == (WON, None)


def test_prop_voids(nhl_fixture):
    result, stats = props_game(nhl_fixture, "reg")
    later = START + timedelta(hours=3)
    scratched = prop("goals", OVER, 8470000, 0.5)  # not in the lineup
    backup = prop("anytime_goal", "yes", STOLARZ)  # dressed, never on the ice
    assert leg_verdict(scratched, result, later, VOID_AFTER, stats) == (
        VOID,
        "the player didn't play",
    )
    assert leg_verdict(backup, result, later, VOID_AFTER, stats) == (
        VOID,
        "the player didn't play",
    )
    # stats unreadable: pending, then void once void_after passed
    points = prop("points", OVER, MATTHEWS, 1.5)
    assert leg_verdict(points, result, later, VOID_AFTER, None) is None
    assert leg_verdict(points, result, START + VOID_AFTER, VOID_AFTER, None) == (
        VOID,
        "the player stats were unavailable",
    )
    called_off = GameResult(result.game_id, "FUT", "PPD", None)
    assert leg_verdict(points, called_off, later, VOID_AFTER, None) == (
        VOID,
        "postponed or cancelled",
    )
    never = GameResult(result.game_id, "LIVE", "OK", None)
    assert leg_verdict(points, never, START + VOID_AFTER, VOID_AFTER, None) == (
        VOID,
        "not final in time",
    )
    bad = leg(Selection("points", "yes", None, MATTHEWS), "TOR", "DET")
    assert leg_verdict(bad, result, later, VOID_AFTER, stats) == (VOID, "the pick can't be graded")


def test_unreadable_player_stats_raise(nhl_fixture):
    result, _ = props_game(nhl_fixture, "reg")
    boxscore = nhl_fixture("boxscore_props_reg")
    goals = result.goals or ()
    del boxscore["playerByGameStats"]["homeTeam"]["forwards"][0]["sog"]
    with pytest.raises(KeyError):
        game_stats(boxscore, goals)
    boxscore = nhl_fixture("boxscore_props_reg")
    boxscore["playerByGameStats"]["awayTeam"]["goalies"][0]["saves"] = "26"
    with pytest.raises(ValueError):
        game_stats(boxscore, goals)
    with pytest.raises(ValueError):
        game_stats(
            {
                "playerByGameStats": {
                    t: {"forwards": [], "defense": [], "goalies": []}
                    for t in ("awayTeam", "homeTeam")
                }
            },
            goals,
        )
    landing = nhl_fixture("landing_props_reg")
    landing["summary"]["scoring"][0]["goals"][0]["playerId"] = None
    assert game_result(landing).goals is None
    assert game_result({**landing, "summary": {}}).goals is None
