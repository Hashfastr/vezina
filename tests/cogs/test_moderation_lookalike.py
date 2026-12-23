"""Moderation cog + fake Discord links (vezina.moderation.impersonation): a
member is quarantined with the friendly link DM, staff are only reported."""

from types import SimpleNamespace

import discord

from tests.cogs.test_moderation import env as base_env  # noqa: F401 (fixture)
from tests.cogs.test_moderation import fake_message
from tests.cogs.test_moderation_virustotal import (
    assert_reported_only,
    deleted,
    env,  # noqa: F401 (fixture)
    post,
    settle,
)
from vezina.cogs import moderation as mod
from vezina.moderation import quarantine
from vezina.moderation.actions import QUARANTINE_MINUTES

FAKE = "https://discord.gg.xyz.cc/nitro"


async def test_fake_discord_link_quarantines_with_the_link_notice(env):  # noqa: F811
    msg = post(env, env.author, f"free nitro {FAKE}")
    await env.cog.on_message(msg)

    assert deleted(env) == [msg.id]
    assert env.author.timeout.await_args.args[0].total_seconds() == QUARANTINE_MINUTES * 60
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)
    report = env.reports.send.await_args_list[0].kwargs
    assert "Security alert" in report["content"]
    detected = report["embed"].fields[0].value
    assert "pretends to be Discord: `discord[.]gg[.]xyz[.]cc` (embedded official domain)" in (
        detected
    )
    assert "flagged as unsafe" in env.author.send.await_args.args[0]
    await settle(env)
    assert env.lookups == []  # removed: never looked up


async def test_quoted_fake_discord_link_is_high_not_quarantine(env):  # noqa: F811
    msg = post(env, env.author, "is `https://dlscord.com/gift` a scam?")
    await env.cog.on_message(msg)
    assert deleted(env) == [msg.id]
    assert env.author.timeout.await_args.args[0].total_seconds() == 60 * 60  # HIGH
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)
    dm = env.author.send.await_args.args[0]
    assert "a fake Discord link (a common scam)" in dm and "without the link itself" in dm


async def test_edited_in_fake_discord_link_is_caught(env):  # noqa: F811
    msg = fake_message(env.author, env.guild, env.general, f"edited: {FAKE}")
    await env.cog.on_raw_message_edit(SimpleNamespace(message=msg))
    assert deleted(env) == [msg.id]
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)


async def test_staff_fake_discord_link_is_reported_only(env):  # noqa: F811
    env.author.guild_permissions = discord.Permissions(administrator=True)
    msg = post(env, env.author, f"look {FAKE}")
    await env.cog.on_message(msg)

    report = assert_reported_only(env, env.author)  # at once: no settle()
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)
    detected = report["embed"].fields[0].value
    assert "staff link pretends to be Discord: `discord[.]gg[.]xyz[.]cc`" in detected
    env.bot.dispatch.assert_called_once_with(mod.CLEAN_MESSAGE, msg, flagged=True)
    await settle(env)


async def test_staff_real_discord_link_is_not_reported(env):  # noqa: F811
    env.author.guild_permissions = discord.Permissions(administrator=True)
    msg = post(env, env.author, "https://discord.gg/abc")
    await env.cog.on_message(msg)
    await settle(env)
    env.reports.send.assert_not_awaited()
    env.bot.dispatch.assert_called_once_with(mod.CLEAN_MESSAGE, msg)
