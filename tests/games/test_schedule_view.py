import dataclasses
from datetime import UTC, datetime, timedelta

from vezina.games import schedule_view as sv
from vezina.nhl.models import ScheduledGame, parse_schedule

NOW = datetime(2026, 11, 24, 12, tzinfo=UTC)


def club(nhl_fixture):
    return [ScheduledGame.from_api(g) for g in nhl_fixture("club_schedule_CHI")["games"]]


def test_next_team_games_skips_played_ones(nhl_fixture):
    games = sv.next_team_games(club(nhl_fixture), NOW)
    assert len(games) == 5
    assert all(g.start_utc > NOW and g.state not in ("OFF", "FINAL") for g in games)
    assert games == sorted(games, key=lambda g: g.start_utc)


def test_next_league_games_covers_two_days(nhl_fixture):
    games = sv.next_league_games(parse_schedule(nhl_fixture("schedule")), NOW)
    assert games and all(
        NOW - sv.STARTED_GRACE <= g.start_utc < NOW + timedelta(days=2) for g in games
    )


def test_live_and_postponed_games_are_labelled():
    base = ScheduledGame(1, "MIN", "CHI", NOW - timedelta(hours=1), "LIVE")
    assert sv.next_team_games([base], NOW) == [base]  # in progress counts as upcoming
    assert sv.team_line(base, "CHI", str) == "🔴 Live now · vs MIN"
    later = dataclasses.replace(base, start_utc=NOW + timedelta(days=1), state="FUT")
    ts = int(later.start_utc.timestamp())
    assert sv.team_line(later, "MIN", str) == f"<t:{ts}:f> (<t:{ts}:R>) · @ CHI"
    off = dataclasses.replace(later, schedule_state="PPD")
    assert "postponed" in sv.league_line(off, str)
    assert sv.league_line(later, lambda a: f"[{a}]").startswith("[MIN] @ [CHI] · ")


# ---- /nextgame (vezina-bof.2) ------------------------------------------------


def test_next_game_is_the_soonest_still_to_play(nhl_fixture):
    games = club(nhl_fixture)
    assert sv.next_game(games, NOW) == sv.next_team_games(games, NOW)[0]
    assert sv.next_game(games, datetime(2030, 1, 1, tzinfo=UTC)) is None


def test_next_game_prefers_the_game_on_now():
    on = ScheduledGame(1, "MIN", "CHI", NOW - timedelta(hours=1), "LIVE")
    later = ScheduledGame(2, "CHI", "DAL", NOW + timedelta(days=2), "FUT")
    assert sv.next_game([later, on], NOW) == on


def test_eastern_text_is_the_nhls_time_zone():
    # 00:00 UTC on Dec 13 is 7 PM Eastern (EST) on Dec 12
    assert sv.eastern_text(datetime(2026, 12, 13, tzinfo=UTC)) == "Sat Dec 12, 7:00 PM ET"
    # summer time: 23:30 UTC is 7:30 PM EDT
    assert sv.eastern_text(datetime(2026, 10, 7, 23, 30, tzinfo=UTC)) == "Wed Oct 7, 7:30 PM ET"


def test_next_game_lines_home_with_venue_and_event():
    start = datetime(2026, 12, 13, tzinfo=UTC)
    game = ScheduledGame(1, "MIN", "CAR", start, "FUT", venue="Lenovo Center")
    lines = sv.next_game_lines(game, "CAR", lambda a: f"[{a}]", "https://discord.com/events/1/2")
    assert lines == [
        "Home vs [MIN]",
        f"📅 Sat Dec 12, 7:00 PM ET (<t:{int(start.timestamp())}:R>)",
        "📍 Lenovo Center, Raleigh, NC",
        "🗓️ [Discord event](https://discord.com/events/1/2)",
    ]


def test_next_game_lines_away_without_venue_or_event():
    game = ScheduledGame(1, "MIN", "CAR", datetime(2026, 12, 13, tzinfo=UTC), "FUT")
    lines = sv.next_game_lines(game, "MIN", str, None)
    assert lines[0] == "Away at CAR"
    assert len(lines) == 2  # no venue known, no event


def test_next_game_lines_live_and_postponed():
    start = datetime(2026, 12, 13, tzinfo=UTC)
    live = ScheduledGame(1, "MIN", "CAR", start, "LIVE")
    assert sv.next_game_lines(live, "CAR", str, None)[1] == (
        "🔴 Live now (started Sat Dec 12, 7:00 PM ET)"
    )
    off = dataclasses.replace(live, state="FUT", schedule_state="PPD")
    assert sv.next_game_lines(off, "CAR", str, None)[1] == (
        "📅 Postponed (was Sat Dec 12, 7:00 PM ET)"
    )
