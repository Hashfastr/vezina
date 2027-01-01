import logging

import pytest

from tests.data import nhl_json
from vezina.nhl.models import parse_clock
from vezina.nhl.toi import (
    Shift,
    Skater,
    mmss,
    parse_roster,
    parse_shifts,
    skater_toi,
    units,
)

CAR_C = Skater(1, "S. Aho", "CAR", "C")
CAR_L = Skater(2, "A. Svechnikov", "CAR", "L")
CAR_R = Skater(3, "W. Carrier", "CAR", "R")
CAR_C2 = Skater(4, "J. Staal", "CAR", "C")
CAR_D1 = Skater(5, "J. Slavin", "CAR", "D")
CAR_D2 = Skater(6, "J. Chatfield", "CAR", "D")
CAR_D3 = Skater(7, "K. Miller", "CAR", "D")
CAR_G = Skater(8, "F. Andersen", "CAR", "G")
EDM_C = Skater(11, "C. McDavid", "EDM", "C")
EDM_L = Skater(12, "Z. Hyman", "EDM", "L")
EDM_R = Skater(13, "V. Podkolzin", "EDM", "R")
# away team first, as a boxscore lists it
ROSTER = {
    s.player_id: s
    for s in (EDM_C, EDM_L, EDM_R, CAR_C, CAR_L, CAR_R, CAR_C2, CAR_D1, CAR_D2, CAR_D3, CAR_G)
}


def shift(skater: Skater, start: int, end: int, period: int = 1) -> Shift:
    return Shift(skater.player_id, skater.team, period, start, end)


def row(**overrides):
    base = {
        "playerId": 1,
        "teamAbbrev": "CAR",
        "period": 1,
        "startTime": "00:10",
        "endTime": "00:55",
        "duration": "00:45",
        "typeCode": 517,
    }
    return base | overrides


@pytest.fixture(scope="module")
def game():
    """The recorded game's shifts, roster and boxscore (shift chart and boxscore
    of the same game)."""
    box = nhl_json("boxscore_final")
    return parse_shifts(nhl_json("shiftcharts_final")), parse_roster(box), box


def test_parse_shifts_reads_a_shift_in_seconds_into_the_period():
    assert parse_shifts({"data": [row(period=2, startTime="12:34", endTime="13:20")]}) == [
        Shift(player_id=1, team="CAR", period=2, start=754, end=800)
    ]


def test_parse_shifts_skips_goals_open_and_empty_shifts():
    """505 rows are goal events; a live game's current shift has no duration or
    end yet; a zero-length shift adds nothing."""
    data = {
        "data": [
            row(typeCode=505, duration=None),
            row(duration=None),
            row(duration=""),
            row(endTime=None),
            row(startTime=""),
            row(startTime="05:00", endTime="05:00", duration="00:00"),
            row(playerId=9),
        ]
    }
    assert [s.player_id for s in parse_shifts(data)] == [9]


def test_parse_shifts_logs_and_skips_malformed_rows(caplog):
    data = {
        "data": [
            row(startTime="1:2:3"),
            row(playerId=None),
            {k: v for k, v in row().items() if k != "teamAbbrev"},
            None,
            row(playerId=9),
        ]
    }
    with caplog.at_level(logging.WARNING, logger="vezina.nhl.toi"):
        assert [s.player_id for s in parse_shifts(data)] == [9]
    assert len(caplog.records) == 4
    assert parse_shifts({}) == []


def test_recorded_shift_chart_keeps_only_shifts(game):
    shifts, _, _ = game
    data = nhl_json("shiftcharts_final")["data"]
    assert any(r["typeCode"] == 505 for r in data)
    assert len(shifts) == sum(r["typeCode"] == 517 for r in data)


def test_parse_roster_reads_both_teams_of_the_boxscore(game):
    _, roster, box = game
    stats = box["playerByGameStats"]
    assert len(roster) == sum(
        len(stats[side][group])
        for side in ("awayTeam", "homeTeam")
        for group in ("forwards", "defense", "goalies")
    )
    assert roster[8473533] == Skater(8473533, "J. Staal", "CAR", "C")
    assert {s.team for s in roster.values()} == {"EDM", "CAR"}
    assert {s.position for s in roster.values()} == {"C", "L", "R", "D", "G"}


def test_parse_roster_skips_malformed_players():
    box = {
        "awayTeam": {"abbrev": "EDM"},
        "homeTeam": {},
        "playerByGameStats": {
            "awayTeam": {"forwards": [{"playerId": 11, "position": "C"}], "goalies": None},
            "homeTeam": {"defense": [{"playerId": 5, "name": {"default": "J. Slavin"}}]},
        },
    }
    assert parse_roster(box) == {}


def test_whole_game_toi_matches_the_boxscore(game):
    """Every skater's toi within 3 s of the boxscore's, despite the shifts the
    API repeats (Dach and Emberson have one listed twice)."""
    shifts, roster, box = game
    want = {
        p["playerId"]: parse_clock(p["toi"])
        for side in ("awayTeam", "homeTeam")
        for group in ("forwards", "defense")
        for p in box["playerByGameStats"][side][group]
    }
    toi = skater_toi(shifts, roster)
    got = {skater.player_id: seconds for team in toi.values() for skater, seconds in team}
    assert got.keys() == want.keys()  # goalies left out
    for player_id, seconds in want.items():
        assert seconds is not None
        assert abs(got[player_id] - seconds) <= 3, roster[player_id].name
    assert list(toi) == ["EDM", "CAR"]


def test_period_toi_adds_up_to_the_game(game):
    shifts, roster, _ = game
    whole = {s: n for team in skater_toi(shifts, roster).values() for s, n in team}
    by_period = [
        {s: n for team in skater_toi(shifts, roster, period).values() for s, n in team}
        for period in (1, 2, 3)
    ]
    assert all(0 < len(p) <= len(whole) for p in by_period)
    for skater, seconds in whole.items():
        assert sum(p.get(skater, 0) for p in by_period) == seconds
    assert skater_toi(shifts, roster, 4) == {"EDM": [], "CAR": []}


def test_skater_toi_orders_most_first_then_by_name_and_skips_others():
    shifts = [
        shift(CAR_C, 0, 40),
        shift(CAR_L, 0, 30),
        shift(CAR_R, 10, 40),
        shift(CAR_C, 0, 60, period=2),
        shift(CAR_G, 0, 1200),
        Shift(99, "CAR", 1, 0, 100),  # not in the roster
        shift(EDM_C, 0, 5),
    ]
    assert skater_toi(shifts, ROSTER) == {
        "EDM": [(EDM_C, 5)],
        "CAR": [(CAR_C, 100), (CAR_L, 30), (CAR_R, 30)],
    }
    assert skater_toi(shifts, ROSTER, period=2) == {"EDM": [], "CAR": [(CAR_C, 60)]}


def test_skater_toi_counts_overlapping_shifts_once():
    shifts = [shift(CAR_C, 0, 40), shift(CAR_C, 0, 40), shift(CAR_C, 30, 50)]
    assert skater_toi(shifts, ROSTER)["CAR"] == [(CAR_C, 50)]


def test_units_credit_exactly_three_forwards_and_exactly_two_defence():
    shifts = [
        # 0-30: a line; 30-40: a power play's 4 forwards; 40-50: a penalty kill's 2
        shift(CAR_C, 0, 40),
        shift(CAR_L, 0, 50),
        shift(CAR_R, 0, 40),
        shift(CAR_C2, 30, 50),
        # 0-40: a pair; 40-50: 3 defencemen; 50-60: 1
        shift(CAR_D1, 0, 50),
        shift(CAR_D2, 0, 50),
        shift(CAR_D3, 40, 60),
        shift(CAR_G, 0, 60),
    ]
    result = units(shifts, ROSTER)
    assert result.lines["CAR"] == [((CAR_C, CAR_L, CAR_R), 30)]
    assert result.pairs["CAR"] == [((CAR_D2, CAR_D1), 40)]
    assert result.lines["EDM"] == result.pairs["EDM"] == []


def test_units_never_mix_periods():
    """Aho's 1st-period seconds and the wings' 2nd-period seconds at the same
    clock time make no line."""
    shifts = [
        shift(CAR_C, 0, 30, period=1),
        shift(CAR_L, 0, 30, period=2),
        shift(CAR_R, 0, 30, period=2),
        shift(CAR_C2, 0, 10, period=2),
    ]
    assert units(shifts, ROSTER).lines["CAR"] == [((CAR_C2, CAR_L, CAR_R), 10)]
    assert units(shifts, ROSTER, period=1).lines["CAR"] == []


def test_units_count_each_team_apart_and_skip_unknown_players():
    shifts = [
        shift(CAR_C, 0, 20),
        shift(CAR_L, 0, 20),
        Shift(99, "CAR", 1, 0, 20),  # not in the roster: still 2 known forwards
        shift(EDM_C, 0, 20),
        shift(EDM_L, 0, 20),
        shift(EDM_R, 0, 20),
    ]
    result = units(shifts, ROSTER)
    assert result.lines == {"EDM": [((EDM_C, EDM_L, EDM_R), 20)], "CAR": []}


def test_units_order_longest_first_then_by_names():
    """A line lists its centre, left and right wing (not by name); equal units
    order by their players' names."""
    aho_line = [shift(s, 0, 20) for s in (CAR_C, CAR_L, CAR_R)]
    staal_line = [shift(s, 100, 130) for s in (CAR_C2, CAR_L, CAR_R)]
    assert units(aho_line + staal_line, ROSTER).lines["CAR"] == [
        ((CAR_C2, CAR_L, CAR_R), 30),
        ((CAR_C, CAR_L, CAR_R), 20),
    ]
    staal_line = [shift(s, 100, 120) for s in (CAR_C2, CAR_L, CAR_R)]
    assert units(staal_line + aho_line, ROSTER).lines["CAR"] == [
        ((CAR_C2, CAR_L, CAR_R), 20),  # "J. Staal" before "S. Aho"
        ((CAR_C, CAR_L, CAR_R), 20),
    ]


def test_recorded_game_units(game):
    shifts, roster, _ = game
    result = units(shifts, roster)
    assert list(result.lines) == list(result.pairs) == ["EDM", "CAR"]
    for team in ("EDM", "CAR"):
        for unit_list, size, positions in (
            (result.lines[team], 3, {"C", "L", "R"}),
            (result.pairs[team], 2, {"D"}),
        ):
            seconds = [n for _, n in unit_list]
            assert seconds == sorted(seconds, reverse=True)
            assert all(len(unit) == size for unit, _ in unit_list)
            assert all({s.position for s in unit} <= positions for unit, _ in unit_list)
            assert all(s.team == team for unit, _ in unit_list for s in unit)
    top_line, seconds = result.lines["EDM"][0]
    assert [s.name for s in top_line] == ["C. McDavid", "L. Draisaitl", "V. Podkolzin"]
    assert seconds == 13 * 60 + 1


@pytest.mark.parametrize(
    ("seconds", "text"), [(0, "0:00"), (5, "0:05"), (754, "12:34"), (3600, "60:00")]
)
def test_mmss(seconds, text):
    assert mmss(seconds) == text
