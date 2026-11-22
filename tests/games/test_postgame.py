from datetime import UTC, datetime, timedelta

import pytest

from vezina.games.postgame import (
    format_pct,
    goalie_line,
    postgame_embed,
    should_post,
    star_line,
)
from vezina.nhl.models import GoalieLine, Star, parse_goalies, parse_three_stars

FINAL = datetime(2026, 11, 21, 21, 0, tzinfo=UTC)
ARCHIVE = timedelta(minutes=30)


def test_format_pct():
    assert format_pct(0.912345) == ".912"
    assert format_pct(1.0) == "1.000"
    assert format_pct(None) == "-"


def test_star_lines():
    skater = Star(1, "A. Svechnikov", "CAR", "R", 2, 0, None)
    goalie = Star(3, "P. Kochetkov", "CAR", "G", 0, 0, 0.95)
    assert star_line(skater) == "⭐⭐⭐ **A. Svechnikov** (CAR) - 2 G, 0 A"
    assert star_line(goalie) == "⭐ **P. Kochetkov** (CAR) - .950 SV%"


def test_goalie_line():
    g = GoalieLine("EDM", "D. Levi", 29, 36, 0.805556, 7, "59:56", "L")
    assert goalie_line(g) == "**EDM** D. Levi - 29/36 saves · .806 SV% · 7 GA · L"
    no_decision = GoalieLine("EDM", "X", 1, 1, 1.0, 0, "05:00", None)
    assert goalie_line(no_decision).endswith("0 GA")
    assert "OTL" in goalie_line(GoalieLine("EDM", "X", 1, 2, 0.5, 1, "60:00", "O"))


def test_postgame_embed_from_fixtures(nhl_fixture):
    stars = parse_three_stars(nhl_fixture("landing_final"))
    goalies = parse_goalies(nhl_fixture("boxscore_final"))
    embed = postgame_embed("EDM", "CAR", stars, goalies)
    assert embed.title == "Game summary: EDM at CAR"
    stars_text, goalies_text = embed.fields[0].value, embed.fields[1].value
    assert stars_text is not None and goalies_text is not None
    assert stars_text.count("\n") == 2
    assert "Kochetkov" in goalies_text


def test_postgame_embed_empty():
    embed = postgame_embed("EDM", "CAR", [], [])
    assert embed.fields[0].value == "Not announced yet."
    assert embed.fields[1].value == "Unavailable."


@pytest.mark.parametrize(
    ("has_stars", "minutes_after", "archive", "expected"),
    [
        (True, 0, ARCHIVE, True),  # stars out: post now
        (False, 5, ARCHIVE, False),  # still waiting
        (False, 20, ARCHIVE, True),  # capped at 20 minutes
        (False, 9, timedelta(minutes=15), False),
        (False, 10, timedelta(minutes=15), True),  # 5 minutes before archive
        (False, 0, timedelta(minutes=2), True),  # archive too soon to wait
    ],
)
def test_should_post(has_stars, minutes_after, archive, expected):
    now = FINAL + timedelta(minutes=minutes_after)
    assert should_post(has_stars, FINAL, now, archive) is expected
