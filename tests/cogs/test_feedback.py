from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_category, fake_channel, fake_guild, fake_interaction, invoke
from vezina.cogs import feedback as cog_mod
from vezina.cogs.activity import is_private_command
from vezina.config import Config

T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def env():
    channel = fake_channel("feedback", channel_id=5)
    guild = fake_guild(channels=[channel])
    bot: Any = SimpleNamespace(config=Config(), guilds=[guild], get_guild=lambda _: guild)
    cog = cog_mod.Feedback(bot)
    return SimpleNamespace(cog=cog, guild=guild, channel=channel)


def inter(env, uid=7):
    return fake_interaction(user=SimpleNamespace(id=uid, name="alice"), guild=env.guild)


def test_post_quotes_every_line_and_names_no_one():
    text = cog_mod.feedback_post("first\n\nsecond")
    assert text == f"{cog_mod.HEADER}\n> first\n>\n> second"


def test_post_defangs_links_without_code_blocks():
    text = cog_mod.feedback_post("look [here](https://evil.gg/x)\nand evil.gg")
    assert text == (
        f"{cog_mod.HEADER}\n> look here (https\\[:\\]//evil\\[.\\]gg/x)\n> and evil\\[.\\]gg"
    )
    assert "`" not in text


def test_cooldown():
    cd = cog_mod.Cooldown(timedelta(minutes=5))
    assert cd.wait(1, T0) is None
    assert cd.wait(1, T0 + timedelta(minutes=1)) == timedelta(minutes=4)
    assert cd.wait(2, T0) is None
    assert cd.wait(1, T0 + timedelta(minutes=6)) is None


def test_feedback_is_never_activity_logged():
    assert is_private_command("feedback")


async def test_command_opens_the_modal(env):
    i = inter(env)
    await invoke(env.cog.feedback, env.cog, i)
    assert isinstance(i.response.send_modal.await_args.args[0], cog_mod.FeedbackModal)


async def test_deliver_posts_anonymously(env):
    i = inter(env)
    await env.cog.deliver(i, "the refs are bad")
    (text,) = env.channel.send.await_args.args
    assert "the refs are bad" in text and "alice" not in text and "7" not in text
    kwargs = env.channel.send.await_args.kwargs
    assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    assert kwargs["suppress_embeds"] is True
    assert i.sent[-1][0] == cog_mod.SENT


async def test_an_archived_feedback_namesake_is_not_used(env):
    """After archiving #feedback and /setup, feedback goes to the live one."""
    archived = fake_channel("feedback", fake_category("Archive"), channel_id=4)
    env.guild.text_channels.insert(0, archived)
    await env.cog.deliver(inter(env), "the refs are bad")
    archived.send.assert_not_awaited()
    env.channel.send.assert_awaited_once()


async def test_cooldown_applies_and_failure_frees_it(env):
    await env.cog.deliver(inter(env), "one")
    again = inter(env)
    await env.cog.deliver(again, "two")
    assert "Try again in" in again.sent[-1][0]
    env.channel.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "x"))
    other = inter(env, uid=8)
    await env.cog.deliver(other, "three")
    assert other.sent[-1][0] == cog_mod.FAILED
    env.channel.send = AsyncMock()
    retry = inter(env, uid=8)
    await env.cog.deliver(retry, "three")
    assert retry.sent[-1][0] == cog_mod.SENT


async def test_missing_channel_and_blank_text(env):
    env.guild.text_channels.clear()
    i = inter(env)
    await env.cog.deliver(i, "hello")
    assert i.sent[-1][0] == cog_mod.FAILED
    blank = inter(env, uid=9)
    await env.cog.deliver(blank, "   ")
    assert blank.sent[-1][0] == "Nothing to send."
