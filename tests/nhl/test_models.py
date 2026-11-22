from vezina.nhl.models import PlayByPlay, parse_schedule, parse_standings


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
