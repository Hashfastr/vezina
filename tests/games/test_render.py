from datetime import UTC, datetime

import discord

from vezina.games import render
from vezina.nhl.models import parse_standings

START = datetime(2026, 11, 22, 0, 0, tzinfo=UTC)


def standings(nhl_fixture):
    return {s.abbrev: s for s in parse_standings(nhl_fixture("standings"))}


def fields(embed: discord.Embed) -> dict[str | None, str]:
    return {f.name: f.value or "" for f in embed.fields}


def test_pregame_embed_full(nhl_fixture):
    table = standings(nhl_fixture)
    embed = render.pregame_embed("CAR", "NYR", START, table, nhl_fixture("landing_pre"))
    assert embed.title == "Carolina Hurricanes @ New York Rangers"
    assert embed.description is not None
    assert str(int(START.timestamp())) in embed.description
    f = fields(embed)
    assert table["CAR"].record in f["CAR"] and f"{table['NYR'].points} pts" in f["NYR"]
    assert "L10" in f["CAR"] and "Streak" in f["CAR"]
    leaders = f["Skater leaders (last 5 games)"]
    assert leaders.startswith("```\n") and leaders.endswith("\n```")
    rows = leaders.strip("`\n").split("\n")
    assert rows[0].split() == ["CAR", "NYR"]
    assert rows[1].startswith("Points") and "S. Aho (9)" in rows[1]
    assert rows[1].endswith("A. Lafrenière (6)")
    # columns line up: every away cell starts at the same offset as the header
    assert rows[1].index("S. Aho") == rows[0].index("CAR")
    assert "J. Korpisalo · 3-0-0 · 1.67 GAA · .940 SV%" in f["NYR goalies"]
    assert "P. Kochetkov" in f["CAR goalies"]


def test_pregame_embed_without_matchup_or_standings(nhl_fixture):
    landing = nhl_fixture("landing_pre")
    del landing["matchup"]
    embed = render.pregame_embed("CAR", "NYR", START, {}, landing)
    assert list(fields(embed)) == ["CAR", "NYR", "📺 Where to watch"]
    assert fields(embed)["CAR"] == "No standings yet"
    bare = render.pregame_embed("CAR", "NYR", START, {}, None)
    assert fields(bare)["📺 Where to watch"] == render.STREAMING_NOTE
    assert render.STREAMING_NOTE == (
        "Out-of-market streams: ESPN+ (US), Sportsnet+ (Canada), NHL.TV (elsewhere). "
        "Local blackouts apply."
    )


def test_partial_matchup_is_tolerated():
    matchup = {
        "skaterComparison": {"leaders": [{"category": "goals", "awayLeader": {}}, {}]},
        "goalieComparison": {"homeTeam": {"leaders": [{"name": {"default": "X"}}]}},
    }
    embed = render.pregame_embed("XXX", "YYY", START, {}, {"matchup": matchup})
    assert embed.title == "XXX @ YYY"
    assert fields(embed) == {
        "XXX": "No standings yet",
        "YYY": "No standings yet",
        "YYY goalies": "X",
        "📺 Where to watch": render.STREAMING_NOTE,
    }


def test_broadcast_lines(nhl_fixture):
    tv = nhl_fixture("landing_pre")["tvBroadcasts"]
    assert render.broadcast_lines(tv, "CAR", "NYR") == [
        "🇺🇸 NHLN · CAR: HHN, CARNHL · NYR: MSG",
        "🇨🇦 SN, TVAS",
    ]


def test_broadcast_lines_skips_junk_and_duplicates():
    tv = [
        {"countryCode": "US", "market": "N", "network": "TNT ", "sequenceNumber": 1},
        {"countryCode": "US", "market": "N", "network": "TNT", "sequenceNumber": 2},
        {"countryCode": "US", "market": "?", "network": "X"},
        {"countryCode": "SE", "market": "N", "network": "Viaplay"},
        {"countryCode": "US", "market": "H", "network": ""},
    ]
    assert render.broadcast_lines(tv, "AAA", "BBB") == ["🇺🇸 TNT", "SE Viaplay"]
    assert render.broadcast_lines([], "AAA", "BBB") == []


def test_watch_lines_group_by_country_then_national_and_local(nhl_fixture):
    """/tv and /nextgame (vezina-bof.2): US, Canada, then the rest; national first."""
    tv = nhl_fixture("landing_pre")["tvBroadcasts"]
    assert render.watch_lines(tv, "CAR", "NYR") == [
        "**🇺🇸 United States**",
        "National: NHLN",
        "Hurricanes (local): HHN, CARNHL",
        "Rangers (local): MSG",
        "**🇨🇦 Canada**",
        "National: SN, TVAS",
    ]


def test_watch_lines_other_countries_and_unknown_teams():
    tv = [
        {"countryCode": "SE", "market": "N", "network": "Viaplay"},
        {"market": "H", "network": "Local"},
        {"countryCode": "US", "market": "?", "network": "X"},
    ]
    assert render.watch_lines(tv, "AAA", "BBB") == [
        "**Elsewhere**",
        "BBB (local): Local",
        "**SE**",
        "National: Viaplay",
    ]


def test_watch_text_ends_with_the_streams():
    assert render.watch_text([], "AAA", "BBB") == "No TV listings yet.\n\n" + render.STREAMING_NOTE
    tv = [{"countryCode": "CA", "market": "N", "network": "SN"}]
    assert render.watch_text(tv, "AAA", "BBB").startswith("**🇨🇦 Canada**\nNational: SN\n\n")


def test_pregame_embed_where_to_watch(nhl_fixture):
    embed = render.pregame_embed("CAR", "NYR", START, {}, nhl_fixture("landing_pre"))
    watch = fields(embed)["📺 Where to watch"]
    assert watch.splitlines()[0].startswith("🇺🇸 NHLN")
    assert watch.endswith(render.STREAMING_NOTE)


def test_skater_table_alignment_and_sanitising():
    leader = lambda cat, a, b: {  # noqa: E731
        "category": cat,
        "awayLeader": {"name": {"default": a}, "value": 9},
        "homeLeader": {"name": {"default": b}, "value": 4},
    }
    matchup = {
        "skaterComparison": {
            "leaders": [
                leader("points", "L. Draisaitl", "J. Neighbours"),
                leader("assists", "A`B", "X" * 40),
            ]
        }
    }
    table = render.skater_table(matchup, "EDM", "STL")
    assert table == (
        "```\n"
        "         EDM               STL\n"
        "Points   L. Draisaitl (9)  J. Neighbours (4)\n"
        "Assists  A'B (9)           " + "X" * 19 + "…\n"
        "```"
    )
    assert render.skater_table({}, "EDM", "STL") is None


def test_season_matchup_from_club_stats(nhl_fixture):
    matchup = render.season_matchup(nhl_fixture("club_stats_EDM"), nhl_fixture("club_stats_CAR"))
    table = render.skater_table(matchup, "EDM", "CAR")
    assert table is not None
    rows = table.strip("`\n").split("\n")
    assert rows[1].split("  ")[0] == "Points" and "C. McDavid (58)" in rows[1]
    assert "L. Draisaitl (23)" in rows[2]  # goals leader
    away = render.goalie_lines(matchup["goalieComparison"]["awayTeam"])
    assert away[0].startswith("D. Levi · ") and "GAA" in away[0]  # most starts first
    assert len(away) == 2
    assert render.season_matchup({}, {})["skaterComparison"]["leaders"] == []


def test_pregame_post_draws_the_stats_as_an_image(nhl_fixture):
    import io

    from PIL import Image

    table = standings(nhl_fixture)
    embed, image = render.pregame_post("CAR", "NYR", START, table, nhl_fixture("landing_pre"))
    assert image is not None and image.filename == render.BRIEF_FILENAME
    assert embed.image.url == f"attachment://{render.BRIEF_FILENAME}"
    assert str(int(START.timestamp())) in (embed.description or "")
    assert not embed.fields  # everything else is on the image
    assert embed.footer.text is None  # out-of-market streams are on the image
    with Image.open(io.BytesIO(image.fp.read())) as png:
        assert png.format == "PNG" and png.width == 1092


def test_pregame_brief_contents(nhl_fixture):
    brief = render.pregame_brief("CAR", "NYR", standings(nhl_fixture), nhl_fixture("landing_pre"))
    assert brief.leaders_title == "Skater leaders (last 5 games)"
    assert brief.leaders[0] == ("Points", "S. Aho (9)", "A. Lafrenière (6)")
    assert brief.home.goalies[0] == ("J. Korpisalo", "3-0-0", "1.67", ".940")
    assert brief.away.name == "Carolina Hurricanes" and "pts" in brief.away.record
    assert brief.watch[0].startswith("US  ")
    assert brief.out_of_market == render.OUT_OF_MARKET


def test_pregame_post_falls_back_to_text_when_drawing_fails(nhl_fixture, monkeypatch):
    def boom(_brief):
        raise OSError("no font")

    monkeypatch.setattr(render, "render_brief", boom)
    embed, image = render.pregame_post("CAR", "NYR", START, {}, nhl_fixture("landing_pre"))
    assert image is None
    assert "Skater leaders (last 5 games)" in [f.name for f in embed.fields]


JUNK_LANDING = {
    "matchup": {
        "skaterComparison": {"contextLabel": 5, "leaders": [None, {"category": 7}]},
        "goalieComparison": {
            "awayTeam": None,
            "homeTeam": {
                "leaders": [{"name": None, "record": None, "gaa": "2.1", "savePctg": True}]
            },
        },
    },
    "tvBroadcasts": [
        None,
        {"countryCode": None, "market": "N", "network": "X", "sequenceNumber": None},
        {"countryCode": "US", "market": "N", "network": "TNT", "sequenceNumber": 2},
    ],
}


def test_nulls_and_junk_in_the_landing_are_left_out():
    """The landing is undocumented: nulls and odd types must not break the post."""
    embed = render.pregame_embed("CAR", "NYR", START, {}, JUNK_LANDING)
    f = fields(embed)
    assert f["NYR goalies"] == "?"  # no name, record, GAA or SV% worth showing
    assert f["📺 Where to watch"].startswith("🇺🇸 TNT\n")  # unknown country listed after
    assert not any("Skater leaders" in (name or "") for name in f)
    brief = render.pregame_brief("CAR", "NYR", {}, JUNK_LANDING)
    assert brief.home.goalies == [("?", "-", "-", "-")] and brief.away.goalies == []
    assert brief.leaders == [] and brief.leaders_title == "Skater leaders"
    for landing in ({"matchup": None, "tvBroadcasts": None}, {"matchup": "x"}, None):
        assert render.pregame_brief("CAR", "NYR", {}, landing).leaders == []
        assert list(fields(render.pregame_embed("CAR", "NYR", START, {}, landing))) == [
            "CAR",
            "NYR",
            "📺 Where to watch",
        ]


def test_pregame_post_never_raises(monkeypatch):
    def boom(*_args):
        raise ValueError("odd landing")

    monkeypatch.setattr(render, "render_brief", boom)
    monkeypatch.setattr(render, "pregame_embed", boom)
    embed, image = render.pregame_post("CAR", "NYR", START, {}, {})
    assert image is None and not embed.fields
    assert embed.title == "Carolina Hurricanes @ New York Rangers"
    assert str(int(START.timestamp())) in (embed.description or "")
