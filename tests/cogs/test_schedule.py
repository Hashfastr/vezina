from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import discord
import httpx
import pytest

from tests.fakes import fake_interaction, frozen_datetime
from vezina import names
from vezina.cogs import schedule as cog_mod
from vezina.games import event_store, schedule_view, store
from vezina.games.command_texts import TV_ELSEWHERE
from vezina.games.render import STREAMING_NOTE
from vezina.games.sched_events import event_spec
from vezina.nhl.models import ScheduledGame, parse_schedule
from vezina.nhl.teams import BY_ABBREV
from vezina.services.text import NHL_DOWN

# The fixtures' upcoming games are only upcoming before this (vezina-oob).
NOW = datetime(2026, 11, 24, 12, tzinfo=UTC)


@pytest.fixture
def env(nhl_fixture, monkeypatch, db):
    monkeypatch.setattr(cog_mod, "datetime", frozen_datetime(NOW))
    nhl = SimpleNamespace(
        club_schedule=AsyncMock(
            return_value=[
                ScheduledGame.from_api(g) for g in nhl_fixture("club_schedule_CHI")["games"]
            ]
        ),
        schedule=AsyncMock(return_value=parse_schedule(nhl_fixture("schedule"))),
        landing=AsyncMock(return_value=nhl_fixture("landing_pre")),
    )
    bot = SimpleNamespace(nhl=nhl, db=db)
    return cog_mod.Schedule(cast(Any, bot)), nhl


def interaction(category_name):
    channel = SimpleNamespace(category=SimpleNamespace(name=category_name))
    return fake_interaction(channel=channel, guild=SimpleNamespace(id=42, emojis=[]))


async def run(cog, inter):
    await cast(Any, cog.schedule.callback)(cog, inter)
    inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    call = inter.followup.send.await_args
    assert call.kwargs["ephemeral"] is True  # only the caller sees it
    return call


async def test_team_channel_shows_that_teams_next_five(env):
    cog, nhl = env
    chi = BY_ABBREV["CHI"]
    embed = (await run(cog, interaction(names.team_category(chi)))).kwargs["embed"]
    nhl.club_schedule.assert_awaited_once_with("CHI")
    nhl.schedule.assert_not_awaited()
    assert embed.title.startswith("Chicago Blackhawks")
    lines = embed.description.split("\n")
    assert len(lines) == 5
    first = int(datetime(2026, 11, 26, 2, 40, tzinfo=UTC).timestamp())  # first FUT game
    assert lines[0].startswith(f"<t:{first}:f>")


async def test_other_channels_show_the_next_two_days(env):
    cog, nhl = env
    embed = (await run(cog, interaction("General"))).kwargs["embed"]
    nhl.schedule.assert_awaited_once()
    nhl.club_schedule.assert_not_awaited()
    assert embed.title == "NHL games in the next 2 days"


async def test_thread_with_uncached_parent_falls_back_to_the_league(env):
    from unittest.mock import MagicMock, PropertyMock

    cog, nhl = env
    thread = MagicMock(spec=discord.Thread)
    thread.parent = None
    # like discord.py: Thread.category raises when the parent isn't cached
    type(thread).category = PropertyMock(side_effect=discord.ClientException("no parent"))
    inter = interaction(None)
    inter.channel = thread
    embed = (await run(cog, inter)).kwargs["embed"]
    assert embed.title == "NHL games in the next 2 days"
    nhl.club_schedule.assert_not_awaited()


async def test_api_error_gets_a_polite_reply(env):
    cog, nhl = env
    nhl.schedule.side_effect = httpx.HTTPError("down")
    call = await run(cog, interaction(None))
    assert "try again" in call.args[0]


async def test_games_with_an_event_link_to_it(env, db):
    cog, nhl = env
    games = schedule_view.next_league_games(nhl.schedule.return_value, NOW)
    first, second = games[0], games[1]
    await event_store.save(db, 9001, event_spec(first))
    await event_store.save(db, 9002, event_spec(second))
    await event_store.dismiss(db, second.id)  # deleted by hand: no link
    lines = (await run(cog, interaction("General"))).kwargs["embed"].description.split("\n")
    assert lines[0].endswith(" · [Event](https://discord.com/events/42/9001)")
    assert all("[Event]" not in line for line in lines[1:])


async def test_event_links_stop_before_the_embed_limit(env, db, monkeypatch):
    cog, nhl = env
    games = schedule_view.next_league_games(nhl.schedule.return_value, NOW)
    plain = (await run(cog, interaction("General"))).kwargs["embed"].description
    for i, g in enumerate(games):
        await event_store.save(db, 9000 + i, event_spec(g))
    assert len(games) > 2
    link = len(" · [Event](https://discord.com/events/42/9000)")
    monkeypatch.setattr(cog_mod, "EMBED_DESCRIPTION_MAX", len(plain) + 2 * link + 5)
    text = (await run(cog, interaction("General"))).kwargs["embed"].description
    assert len(text) <= cog_mod.EMBED_DESCRIPTION_MAX
    lines = text.split("\n")
    assert ["[Event]" in line for line in lines] == [True, True] + [False] * (len(lines) - 2)


# ---- /nextgame (vezina-bof.2) ------------------------------------------------


async def nextgame(cog, team, inter=None):
    inter = inter or interaction("General")
    await cast(Any, cog.nextgame.callback)(cog, inter, team)
    return inter


async def test_nextgame_shows_the_teams_next_game(env):
    cog, nhl = env
    inter = await nextgame(cog, "chi")
    nhl.club_schedule.assert_awaited_once_with("CHI")
    assert inter.response.deferred == [{"ephemeral": True, "thinking": True}]
    content, kwargs = inter.sent[-1]
    assert content is None and kwargs["ephemeral"] is True  # only the caller sees it
    embed = kwargs["embed"]
    assert embed.title == "Chicago Blackhawks: next game"
    start = int(datetime(2026, 11, 26, 2, 40, tzinfo=UTC).timestamp())  # CHI @ SEA
    assert embed.description == (
        f"Away at Seattle Kraken\n📅 Wed Nov 25, 9:40 PM ET (<t:{start}:R>)"
    )
    assert embed.fields[0].name == "📺 Where to watch"
    assert embed.fields[0].value == "No TV listings yet.\n\n" + STREAMING_NOTE


async def test_nextgame_takes_a_team_name_too(env):
    cog, nhl = env
    await nextgame(cog, "Blackhawks")
    nhl.club_schedule.assert_awaited_once_with("CHI")


async def test_nextgame_unknown_team_is_refused(env):
    cog, nhl = env
    inter = await nextgame(cog, "Nordiques")
    assert inter.sent == [
        ("Unknown team 'Nordiques'; use an abbreviation like CHI.", {"ephemeral": True})
    ]
    nhl.club_schedule.assert_not_awaited()


async def test_nextgame_venue_broadcasts_and_event(env, db):
    cog, nhl = env
    start = datetime(2026, 11, 27, tzinfo=UTC)
    tv = (
        {"countryCode": "US", "market": "N", "network": "TNT"},
        {"countryCode": "US", "market": "H", "network": "CARNHL"},
        {"countryCode": "CA", "market": "N", "network": "SN"},
    )
    game = ScheduledGame(7, "MIN", "CAR", start, "FUT", venue="Lenovo Center", broadcasts=tv)
    nhl.club_schedule.return_value = [game]
    await event_store.save(db, 9001, event_spec(game))
    embed = (await nextgame(cog, "CAR")).sent[-1][1]["embed"]
    assert embed.title == "Carolina Hurricanes: next game"
    assert embed.description.split("\n") == [
        "Home vs Minnesota Wild",
        f"📅 Thu Nov 26, 7:00 PM ET (<t:{int(start.timestamp())}:R>)",
        "📍 Lenovo Center, Raleigh, NC",
        "🗓️ [Discord event](https://discord.com/events/42/9001)",
    ]
    assert embed.fields[0].value == (
        "**🇺🇸 United States**\nNational: TNT\nHurricanes (local): CARNHL\n"
        "**🇨🇦 Canada**\nNational: SN\n\n" + STREAMING_NOTE
    )


async def test_nextgame_without_upcoming_games(env):
    cog, nhl = env
    nhl.club_schedule.return_value = []
    embed = (await nextgame(cog, "CHI")).sent[-1][1]["embed"]
    assert embed.description == "No upcoming games scheduled."
    assert embed.fields == []


async def test_nextgame_api_error_gets_a_polite_reply(env):
    cog, nhl = env
    nhl.club_schedule.side_effect = httpx.HTTPError("down")
    inter = await nextgame(cog, "CHI")
    assert inter.sent[-1] == (NHL_DOWN, {"ephemeral": True})


# ---- /tv (vezina-bof.2) --------------------------------------------------------

GAME_CHANNEL = 555


@pytest.fixture
async def game_channel(db):
    """landing_pre's game (CAR @ NYR) with its text channel open."""
    game = ScheduledGame(2026020373, "CAR", "NYR", NOW, "FUT")
    await store.upsert(db, game)
    await store.update(db, game.id, text_channel_id=GAME_CHANNEL)
    return game


async def tv(cog, channel_id):
    inter = fake_interaction(channel_id=channel_id, guild=SimpleNamespace(id=42, emojis=[]))
    await cast(Any, cog.tv.callback)(cog, inter)
    return inter


async def test_tv_in_a_game_channel_shows_where_to_watch(env, game_channel):
    cog, nhl = env
    inter = await tv(cog, GAME_CHANNEL)
    nhl.landing.assert_awaited_once_with(game_channel.id, cached=True)
    assert inter.response.deferred == [{"ephemeral": True, "thinking": True}]
    content, kwargs = inter.sent[-1]
    assert content is None and kwargs["ephemeral"] is True
    embed = kwargs["embed"]
    assert embed.title == "📺 Where to watch Carolina Hurricanes @ New York Rangers"
    assert embed.description == (
        "**🇺🇸 United States**\n"
        "National: NHLN\n"
        "Hurricanes (local): HHN, CARNHL\n"
        "Rangers (local): MSG\n"
        "**🇨🇦 Canada**\n"
        "National: SN, TVAS\n"
        "\n" + STREAMING_NOTE
    )
    assert embed.colour == discord.Colour(BY_ABBREV["NYR"].color)


async def test_tv_elsewhere_points_to_game_channels(env, game_channel):
    cog, nhl = env
    for channel_id in (GAME_CHANNEL + 1, None):
        inter = await tv(cog, channel_id)
        assert inter.sent == [(TV_ELSEWHERE, {"ephemeral": True})]
    assert "game channel" in TV_ELSEWHERE and "/nextgame" in TV_ELSEWHERE
    nhl.landing.assert_not_awaited()


async def test_tv_without_listings_still_names_the_streams(env, game_channel):
    cog, nhl = env
    nhl.landing.return_value = {"tvBroadcasts": None}
    embed = (await tv(cog, GAME_CHANNEL)).sent[-1][1]["embed"]
    assert embed.description == "No TV listings yet.\n\n" + STREAMING_NOTE


async def test_tv_api_error_gets_a_polite_reply(env, game_channel):
    cog, nhl = env
    nhl.landing.side_effect = httpx.HTTPError("down")
    inter = await tv(cog, GAME_CHANNEL)
    assert inter.sent[-1] == (NHL_DOWN, {"ephemeral": True})
