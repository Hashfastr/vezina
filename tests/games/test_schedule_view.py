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
