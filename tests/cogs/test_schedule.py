from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import discord
import httpx
import pytest

from vezina import names
from vezina.cogs import schedule as cog_mod
from vezina.nhl.models import ScheduledGame, parse_schedule
from vezina.nhl.teams import BY_ABBREV


@pytest.fixture
def env(nhl_fixture):
    nhl = SimpleNamespace(
        club_schedule=AsyncMock(
            return_value=[
                ScheduledGame.from_api(g) for g in nhl_fixture("club_schedule_CHI")["games"]
            ]
        ),
        schedule=AsyncMock(return_value=parse_schedule(nhl_fixture("schedule"))),
    )
    bot = SimpleNamespace(nhl=nhl)
    return cog_mod.Schedule(cast(Any, bot)), nhl


def interaction(category_name):
    channel = SimpleNamespace(category=SimpleNamespace(name=category_name))
    return SimpleNamespace(
        channel=channel,
        guild=SimpleNamespace(emojis=[]),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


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
    assert len(embed.description.split("\n")) == 5


async def test_other_channels_show_the_next_two_days(env):
    cog, nhl = env
    embed = (await run(cog, interaction("General"))).kwargs["embed"]
    nhl.schedule.assert_awaited_once()
    nhl.club_schedule.assert_not_awaited()
    assert embed.title == "NHL games in the next 2 days"


def test_threads_use_their_parent_channels_team():
    from unittest.mock import MagicMock

    chi = BY_ABBREV["CHI"]
    parent = SimpleNamespace(category=SimpleNamespace(name=names.team_category(chi)))
    thread = MagicMock(spec=discord.Thread)
    thread.parent = parent
    thread.category = None  # a thread's own category isn't the team's
    assert cog_mod.channel_team(thread) is chi
    assert cog_mod.channel_team(SimpleNamespace(category=None)) is None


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
