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
from vezina.nhl.models import ScheduledGame, parse_schedule
from vezina.nhl.teams import BY_ABBREV

# The fixtures' upcoming games are only upcoming before this (vezina-oob).
NOW = datetime(2026, 11, 24, 12, tzinfo=UTC)


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # pyright: ignore[reportIncompatibleMethodOverride]
        return NOW if tz is None else NOW.astimezone(tz)


@pytest.fixture
def env(nhl_fixture, monkeypatch):
    monkeypatch.setattr(cog_mod, "datetime", FrozenDatetime)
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
    return fake_interaction(channel=channel, guild=SimpleNamespace(emojis=[]))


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
