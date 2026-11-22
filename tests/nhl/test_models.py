from vezina.nhl.models import PlayByPlay, ScheduledGame, parse_schedule, parse_standings


def test_schedule_state(nhl_fixture):
    games = parse_schedule(nhl_fixture("schedule"))
    assert games[0].schedule_state == "OK" and not games[0].postponed
    raw = nhl_fixture("schedule")["gameWeek"][0]["games"][0]
    assert ScheduledGame.from_api({**raw, "gameScheduleState": "PPD"}).postponed
    del raw["gameScheduleState"]
    assert ScheduledGame.from_api(raw).schedule_state == "OK"


def test_parse_schedule(nhl_fixture):
    games = parse_schedule(nhl_fixture("schedule"))
    assert games
    g = games[0]
    assert g.id == 2026020359 and (g.away, g.home) == ("EDM", "CAR")
    assert g.start_utc.tzinfo is not None


def test_parse_standings(nhl_fixture):
    rows = parse_standings(nhl_fixture("standings"))
    assert len(rows) == 32
    top = rows[0]
    assert top.abbrev == "MIN" and top.record == "17-3-4" and top.points == 38
    assert top.l10 == "8-0-2" and top.streak == "W5"


def test_play_by_play(nhl_fixture):
    pbp = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    assert pbp.state == "OFF"
    orders = [p.sort_order for p in pbp.plays]
    assert orders == sorted(orders)
    goals = [p for p in pbp.plays if p.type == "goal"]
    assert len(goals) == 11
    assert pbp.team_abbrev(goals[0].team_id) in {"EDM", "CAR"}
    assert pbp.players[goals[0].details["scoringPlayerId"]]
    assert pbp.team_abbrev(None) is None


def test_game_clock(nhl_fixture):
    from vezina.nhl.models import GameClock

    pbp = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    assert pbp.clock == GameClock(3, "REG", "00:00", False, False)
    assert pbp.start_utc is not None and pbp.start_utc.tzinfo is not None
    assert GameClock.from_api({}) is None
    assert GameClock.from_api({"periodDescriptor": {}, "clock": {}}) is None


def test_parse_three_stars(nhl_fixture):
    from vezina.nhl.models import parse_three_stars

    stars = parse_three_stars(nhl_fixture("landing_final"))
    assert [s.star for s in stars] == [1, 2, 3]
    first = stars[0]
    assert (first.name, first.team, first.goals, first.assists) == ("A. Svechnikov", "CAR", 2, 0)
    assert parse_three_stars({"summary": {"threeStars": []}}) == []
    assert parse_three_stars({}) == []


def test_parse_goalies_only_those_who_played(nhl_fixture):
    from vezina.nhl.models import parse_goalies

    goalies = parse_goalies(nhl_fixture("boxscore_final"))
    assert [(g.team, g.name) for g in goalies] == [("EDM", "D. Levi"), ("CAR", "P. Kochetkov")]
    levi = goalies[0]
    assert (levi.saves, levi.shots_against, levi.goals_against) == (29, 36, 7)
    assert levi.save_pct is not None and round(levi.save_pct, 3) == 0.806
    assert parse_goalies({}) == []
