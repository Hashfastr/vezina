from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import discord
import httpx
import pytest

from tests.fakes import fake_interaction
from vezina import names
from vezina.cogs import schedule as cog_mod
from vezina.games import event_store, schedule_view
from vezina.games.sched_events import event_spec
from vezina.nhl.models import ScheduledGame, parse_schedule
from vezina.nhl.teams import BY_ABBREV

# The fixtures' upcoming games are only upcoming before this (vezina-oob).
NOW = datetime(2026, 11, 24, 12, tzinfo=UTC)


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # pyright: ignore[reportIncompatibleMethodOverride]
        return NOW if tz is None else NOW.astimezone(tz)


@pytest.fixture
def env(nhl_fixture, monkeypatch, db):
    monkeypatch.setattr(cog_mod, "datetime", FrozenDatetime)
    nhl = SimpleNamespace(
        club_schedule=AsyncMock(
            return_value=[
                ScheduledGame.from_api(g) for g in nhl_fixture("club_schedule_CHI")["games"]
            ]
        ),
        schedule=AsyncMock(return_value=parse_schedule(nhl_fixture("schedule"))),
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
