from vezina.nhl.models import (
    PlayByPlay,
    ScheduledGame,
    parse_clock,
    parse_schedule,
    parse_standings,
)


def test_schedule_state(nhl_fixture):
    games = parse_schedule(nhl_fixture("schedule"))
    assert games[0].schedule_state == "OK" and not games[0].postponed
    raw = nhl_fixture("schedule")["gameWeek"][0]["games"][0]
    assert ScheduledGame.from_api({**raw, "gameScheduleState": "PPD"}).postponed
    del raw["gameScheduleState"]
    assert ScheduledGame.from_api(raw).schedule_state == "OK"


def test_schedule_venue_neutral_site_and_broadcasts(nhl_fixture):
    raw = nhl_fixture("schedule")["gameWeek"][0]["games"][0]
    g = ScheduledGame.from_api(raw)
    assert g.venue == "Lenovo Center" and g.neutral_site is False
    assert [b["network"] for b in g.broadcasts] == ["SN", "NHLN", "HHN", "CARNHL"]
    assert g.broadcasts[0]["countryCode"] == "CA" and g.broadcasts[0]["market"] == "N"

    neutral = ScheduledGame.from_api(
        {**raw, "neutralSite": True, "tvBroadcasts": [None, "x", {"network": "SN"}]}
    )
    assert neutral.neutral_site is True and neutral.broadcasts == ({"network": "SN"},)

    bare = dict(raw)
    for key in ("venue", "neutralSite", "tvBroadcasts"):
        del bare[key]
    g = ScheduledGame.from_api(bare)
    assert (g.venue, g.neutral_site, g.broadcasts) == ("", False, ())
    nulls = ScheduledGame.from_api(
        {**raw, "venue": None, "neutralSite": "yes", "tvBroadcasts": None}
    )
    assert (nulls.venue, nulls.neutral_site, nulls.broadcasts) == ("", False, ())


def test_schedule_extras_left_out_of_equality(nhl_fixture):
    raw = nhl_fixture("schedule")["gameWeek"][0]["games"][0]
    g = ScheduledGame.from_api(raw)
    other = ScheduledGame.from_api({**raw, "venue": {"default": "Elsewhere"}, "neutralSite": True})
    assert g == other and hash(g) == hash(other)  # hashable despite the broadcast dicts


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


def test_parse_standings_skips_a_malformed_row(nhl_fixture, caplog):
    """One bad row must not fail the whole refresh (the stocks game then waits for
    complete standings, see stocks.market.complete_prices)."""
    data = nhl_fixture("standings")
    bad = {**data["standings"][3], "points": None}
    del bad["divisionName"]
    data["standings"][3] = bad
    rows = parse_standings(data)
    assert len(rows) == 31 and bad["teamAbbrev"]["default"] not in {r.abbrev for r in rows}
    assert "malformed NHL standings row" in caplog.text


def test_schedule_game_type(nhl_fixture):
    from vezina.nhl.models import REGULAR_SEASON

    raw = nhl_fixture("schedule")["gameWeek"][0]["games"][0]
    assert ScheduledGame.from_api(raw).game_type == REGULAR_SEASON == 2
    assert ScheduledGame.from_api({**raw, "gameType": 1}).game_type == 1  # preseason
    assert ScheduledGame.from_api({**raw, "gameType": 3}).game_type == 3  # playoffs
    bare = {k: v for k, v in raw.items() if k != "gameType"}
    assert ScheduledGame.from_api(bare).game_type is None
    assert ScheduledGame.from_api({**raw, "gameType": "x"}).game_type is None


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


def test_schedule_skips_malformed_games_and_tolerates_missing_days(nhl_fixture, caplog):
    data = nhl_fixture("schedule")
    good = len(parse_schedule(data))
    day = data["gameWeek"][0]
    day["games"].append({"id": 1, "awayTeam": None, "homeTeam": {"abbrev": "CAR"}})
    day["games"].append({"id": 2})
    data["gameWeek"].append({"date": "2026-11-30", "games": None})
    assert len(parse_schedule(data)) == good
    assert "malformed NHL game" in caplog.text
    assert parse_schedule({}) == []
    assert parse_schedule({"gameWeek": None}) == []


def test_schedule_times_are_utc_and_null_schedule_state_is_ok(nhl_fixture):
    from datetime import UTC, datetime

    raw = nhl_fixture("schedule")["gameWeek"][0]["games"][0]
    game = ScheduledGame.from_api(
        {**raw, "startTimeUTC": "2026-11-21T19:00:00-05:00", "gameScheduleState": None}
    )
    assert game.start_utc == datetime(2026, 11, 22, 0, 0, tzinfo=UTC)
    assert game.start_utc.isoformat() == "2026-11-22T00:00:00+00:00"  # stored as text
    assert not game.postponed


def test_play_by_play_before_puck_drop_and_with_junk(nhl_fixture, caplog):
    d = nhl_fixture("pbp_final")
    fut = {**d, "gameState": "FUT", "plays": None, "rosterSpots": None}
    fut["awayTeam"] = {**d["awayTeam"], "score": None, "sog": None}
    pbp = PlayByPlay.from_api({k: v for k, v in fut.items() if k != "clock"})
    assert pbp.plays == () and pbp.players == {} and pbp.clock is None
    assert (pbp.away.score, pbp.away.sog) == (0, 0)
    assert PlayByPlay.from_api({k: v for k, v in d.items() if k != "plays"}).plays == ()

    good = len(d["plays"])
    d["plays"].append({"sortOrder": 9999, "typeDescKey": "goal"})  # no periodDescriptor
    d["plays"].append({**d["plays"][0], "sortOrder": None})  # can't be ordered
    d["plays"].append({**d["plays"][0], "sortOrder": 10000, "details": None})
    d["rosterSpots"].append({"playerId": 1, "firstName": None, "lastName": {"default": "Solo"}})
    d["rosterSpots"].append({"firstName": {"default": "No id"}})
    pbp = PlayByPlay.from_api(d)
    assert len(pbp.plays) == good + 1 and pbp.plays[-1].details == {}
    assert pbp.players[1] == "Solo"
    # the goal's sort order is kept so the live cursor waits for its fix; the play
    # with no readable sortOrder can't be placed, so it is only logged
    assert pbp.skipped == (9999,)
    assert "malformed NHL play" in caplog.text and "no readable sortOrder" in caplog.text


def test_skipped_sort_orders_are_sorted_and_unique(nhl_fixture):
    d = nhl_fixture("pbp_final")
    for order in (50, "7", 50, "x"):
        d["plays"].append({"sortOrder": order, "typeDescKey": "goal"})
    assert PlayByPlay.from_api(d).skipped == (7, 50)
    assert PlayByPlay.from_api(nhl_fixture("pbp_final")).skipped == ()


def test_three_stars_and_goalies_tolerate_nulls():
    from vezina.nhl.models import parse_goalies, parse_three_stars

    assert parse_three_stars({"summary": None}) == []
    stars = parse_three_stars(
        {
            "summary": {
                "threeStars": [
                    {"star": 2, "name": None, "goals": None},
                    {"name": {"default": "No star number"}},
                    {"star": 1, "name": {"default": "A"}},
                ]
            }
        }
    )
    assert [(s.star, s.name, s.goals) for s in stars] == [(1, "A", 0), (2, "", 0)]
    assert parse_goalies({"playerByGameStats": None, "awayTeam": None}) == []
    box = {
        "awayTeam": {"abbrev": "EDM"},
        "playerByGameStats": {
            "awayTeam": {"goalies": [{"name": {"default": "G"}, "toi": None, "saves": None}]},
            "homeTeam": {"goalies": None},
        },
    }
    assert parse_goalies(box) == []  # no time on ice: did not play


def test_parse_goalies_skips_malformed_entries(nhl_fixture, caplog):
    from vezina.nhl.models import parse_goalies

    box = nhl_fixture("boxscore_final")
    box["playerByGameStats"]["awayTeam"]["goalies"].insert(0, None)
    box["playerByGameStats"]["homeTeam"]["goalies"].append("junk")
    goalies = parse_goalies(box)
    assert [(g.team, g.name) for g in goalies] == [("EDM", "D. Levi"), ("CAR", "P. Kochetkov")]
    assert "malformed NHL goalie" in caplog.text


def test_parse_goalies_skips_a_malformed_team_block(nhl_fixture):
    from vezina.nhl.models import parse_goalies

    box = nhl_fixture("boxscore_final")
    box["playerByGameStats"]["awayTeam"] = ["junk"]
    box["homeTeam"] = "junk"
    assert [(g.team, g.name) for g in parse_goalies(box)] == [("", "P. Kochetkov")]
    assert parse_goalies({"playerByGameStats": "junk"}) == []


def test_parse_clock():
    assert parse_clock("12:34") == 754
    assert parse_clock("0:05") == 5
    assert [parse_clock(t) for t in ("", "--", "12", "1:x", "-1:00")] == [None] * 5
