from datetime import UTC, datetime

from vezina.games.standings import (
    format_pct,
    group_by_division,
    render_division,
    render_standings,
)
from vezina.nhl.models import StandingRow, parse_standings
from vezina.nhl.teams import DIVISIONS
from vezina.services.text import EMBED_DESCRIPTION_MAX


def rows(nhl_fixture):
    return parse_standings(nhl_fixture("standings"))


def test_group_by_division_order_and_ranks(nhl_fixture):
    groups = group_by_division(rows(nhl_fixture))
    assert tuple(groups) == DIVISIONS
    for division, rs in groups.items():
        assert len(rs) == 8
        assert all(r.division == division for r in rs)
        assert [r.division_rank for r in rs] == list(range(1, 9))


def test_format_pct():
    assert format_pct(0.65) == ".650"
    assert format_pct(0.912345) == ".912"
    assert format_pct(1.0) == "1.000"
    assert format_pct(0.0) == ".000"
    assert format_pct(None) == "-"


def test_render_division_content(nhl_fixture):
    rs = group_by_division(rows(nhl_fixture))["Atlantic"]
    embed = render_division("Atlantic", rs, lambda a: f"<:nhl_{a.lower()}:1>")
    assert embed.description is not None and embed.footer.text is not None
    lines = embed.description.splitlines()
    assert len(lines) == 8
    first = rs[0]
    assert lines[0].startswith(f"1. <:nhl_{first.abbrev.lower()}:1> **{first.abbrev}**")
    assert f"GP {first.games_played}" in lines[0]
    assert first.record in lines[0]
    assert f"{first.points} PTS" in lines[0]
    assert f"L10 {first.l10}" in lines[0]
    assert embed.title == "Atlantic Division"
    assert "Updated" in embed.footer.text


def test_render_division_emoji_fallback_and_colour(nhl_fixture):
    rs = group_by_division(rows(nhl_fixture))
    east = render_division("Atlantic", rs["Atlantic"], lambda a: a)
    west = render_division("Pacific", rs["Pacific"], lambda a: a)
    assert east.description is not None
    assert f"1. {rs['Atlantic'][0].abbrev} **" in east.description
    assert east.colour != west.colour


def test_render_standings_four_embeds_within_limits(nhl_fixture):
    when = datetime(2026, 11, 22, tzinfo=UTC)
    long_emoji = "<:nhl_xxx:123456789012345678>"
    embeds = render_standings(rows(nhl_fixture), lambda a: long_emoji, updated=when)
    assert [e.title for e in embeds] == [f"{d} Division" for d in DIVISIONS]
    assert all(len(e.description or "") <= EMBED_DESCRIPTION_MAX for e in embeds)
    assert sum(len(e) for e in embeds) <= 6000
    assert embeds[0].timestamp == when


def test_missing_streak_shows_dash():
    row = StandingRow("TOR", "Atlantic", "Eastern", 0, 0, 0, 0, 0, 0.0, 1, "0-0-0", "")
    embed = render_division("Atlantic", [row], lambda a: a)
    assert embed.description is not None
    assert embed.description.endswith("· -")
