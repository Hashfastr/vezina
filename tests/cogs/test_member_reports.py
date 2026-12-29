from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.cogs.moderation_helpers import BET_PAGE
from tests.fakes import (
    fake_category,
    fake_channel,
    fake_guild,
    fake_interaction,
    http_error,
    invoke,
)
from vezina.bot import EXILE_COMMANDS
from vezina.cogs import member_reports as cog_mod
from vezina.config import Config, ParlaysConfig, WebConfig
from vezina.moderation import member_reports as mr
from vezina.web import links

BOT_ID = 1
TOKEN = "AbC-_0123456789abcdefg"  # token-shaped: 22 base64url characters


@pytest.fixture
def env():
    reports = fake_channel("mod-reports", channel_id=5)
    general = fake_channel("general", channel_id=6)
    general.last_message_id = 99
    general.get_partial_message.return_value.jump_url = "https://discord.com/channels/1/6/99"
    guild = fake_guild(channels=[reports, general])
    config = Config(
        parlays=ParlaysConfig(enabled=True),
        web=WebConfig(enabled=True, port=0, public_url=BET_PAGE),
    )
    bot: Any = SimpleNamespace(config=config, user=SimpleNamespace(id=BOT_ID), journal=MagicMock())
    cog = cog_mod.MemberReports(bot)
    return SimpleNamespace(cog=cog, bot=bot, guild=guild, reports=reports, general=general)


def reporter(uid=7):
    return SimpleNamespace(id=uid, name="alice", mention=f"<@{uid}>")


REPORTED = SimpleNamespace(id=42, name="troll", mention="<@42>")


async def report(env, *, by=7, user=REPORTED, message: str | None = "they were rude"):
    i = fake_interaction(user=reporter(by), guild=env.guild, channel=env.general)
    await invoke(env.cog.report, env.cog, i, user, message)
    return i


def posted_embed(env) -> discord.Embed:
    return env.reports.send.await_args.kwargs["embed"]


async def test_report_reaches_mod_reports_without_pings(env):
    i = await report(env)
    assert i.sent == [(mr.SENT, {"ephemeral": True})]
    kwargs = env.reports.send.await_args.kwargs
    assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    embed = posted_embed(env)
    assert embed.description == "> they were rude"
    fields = {f.name: f.value for f in embed.fields}
    assert fields == {
        "Reported": "<@42> (`42`)",
        "By": "<@7> (`7`)",
        "Channel": "<#6> - [latest message](https://discord.com/channels/1/6/99)",
    }
    env.general.send.assert_not_awaited()  # nothing shows where it was used


async def test_report_defers_before_posting_and_answers_by_followup(env):
    """Posting may wait out #mod-reports' rate limit past the 3 s deadline."""
    i = fake_interaction(user=reporter(), guild=env.guild, channel=env.general)

    async def post(**kwargs):
        assert i.response.deferred == [{"ephemeral": True}]

    env.reports.send = AsyncMock(side_effect=post)
    await invoke(env.cog.report, env.cog, i, REPORTED, "rude")
    env.reports.send.assert_awaited_once()
    i.response.send_message.assert_not_awaited()
    i.followup.send.assert_awaited_once_with(mr.SENT, ephemeral=True)


async def test_refusals_answer_at_once_without_deferring(env):
    i = await report(env, user=SimpleNamespace(id=7, mention="<@7>"))
    i.response.defer.assert_not_awaited()
    i.response.send_message.assert_awaited_once_with(mr.REPORTED_SELF, ephemeral=True)


async def test_report_is_journaled_without_a_mod_log_line(env):
    await report(env)
    env.bot.journal.write.assert_called_once_with(
        "member_report", line=None, user_id=42, by=7, channel_id=6, text="they were rude"
    )


async def test_report_without_a_message(env):
    i = await report(env, message=None)
    assert i.sent[-1][0] == mr.SENT
    assert posted_embed(env).description == mr.NO_MESSAGE


async def test_message_links_are_defanged_and_bet_tokens_hidden(env):
    await report(env, message=f"he posted {BET_PAGE}/{TOKEN} and evil.gg")
    description = posted_embed(env).description or ""
    assert TOKEN not in description
    assert f"bets\\[.\\]example\\[.\\]com/{links.TOKEN_MASK}" in description
    assert "evil\\[.\\]gg" in description
    assert TOKEN not in str(env.bot.journal.write.call_args)


@pytest.mark.parametrize(
    ("user", "refusal"),
    [
        (SimpleNamespace(id=7, mention="<@7>"), mr.REPORTED_SELF),
        (SimpleNamespace(id=BOT_ID, mention=f"<@{BOT_ID}>"), mr.REPORTED_BOT),
    ],
)
async def test_yourself_and_the_bot_are_refused_and_not_counted(env, user, refusal):
    for _ in range(mr.REPORT_LIMIT + 1):
        i = await report(env, user=user)
        assert i.sent == [(refusal, {"ephemeral": True})]
    env.reports.send.assert_not_awaited()
    assert (await report(env)).sent[-1][0] == mr.SENT


async def test_three_reports_per_ten_minutes(env):
    for _ in range(mr.REPORT_LIMIT):
        assert (await report(env)).sent[-1][0] == mr.SENT
    i = await report(env)
    assert i.sent[-1][0].startswith("You can send 3 reports every 10 minutes.")
    assert i.sent[-1][1] == {"ephemeral": True}
    assert env.reports.send.await_count == mr.REPORT_LIMIT
    assert (await report(env, by=8)).sent[-1][0] == mr.SENT  # per member


async def test_undelivered_report_is_not_counted(env):
    env.reports.send = AsyncMock(side_effect=http_error())
    for _ in range(mr.REPORT_LIMIT + 1):
        assert (await report(env)).sent[-1][0] == mr.FAILED
    env.bot.journal.write.assert_not_called()
    env.reports.send = AsyncMock()
    assert (await report(env)).sent[-1][0] == mr.SENT


async def test_missing_or_archived_mod_reports(env):
    env.guild.text_channels.remove(env.reports)
    archived = fake_channel("mod-reports", fake_category("Archive"), channel_id=4)
    env.guild.text_channels.insert(0, archived)
    assert (await report(env)).sent[-1][0] == mr.FAILED
    archived.send.assert_not_awaited()


async def test_works_in_a_thread_and_falls_back_to_the_channel_link(env):
    thread = MagicMock(spec=discord.Thread)
    thread.id, thread.last_message_id = 9, None
    thread.jump_url = "https://discord.com/channels/1/9"
    i = fake_interaction(user=reporter(), guild=env.guild, channel=thread)
    await invoke(env.cog.report, env.cog, i, REPORTED, "here")
    assert i.sent[-1][0] == mr.SENT
    assert {f.name: f.value for f in posted_embed(env).fields}["Channel"] == (
        "<#9> - [latest message](https://discord.com/channels/1/9)"
    )


def test_command_shape():
    command = cog_mod.MemberReports.report
    assert command.name == "report" and command.guild_only
    user, message = command.parameters
    assert (user.name, user.required) == ("user", True)
    assert (message.name, message.required, message.max_value) == ("message", False, mr.TEXT_MAX)
    assert "report" not in EXILE_COMMANDS  # exiled members keep only /feedback
