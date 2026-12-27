"""Moderation cog + banned links (vezina.moderation.linkbans): a banned link is
caught on post or edit without VirusTotal, and a link VirusTotal flags is
banned."""

from types import SimpleNamespace
from typing import Any

import discord
import pytest

from tests.cogs.moderation_helpers import (
    EVIL,
    assert_reported_only,
    deleted,
    fake_message,
    load_link_bans,
    member,
    post,
    settle,
)
from vezina.cogs import moderation as mod
from vezina.moderation import quarantine
from vezina.moderation.actions import QUARANTINE_MINUTES


@pytest.fixture
def env(vt_env):
    return vt_env


async def test_banned_link_is_deleted_and_quarantined_without_virustotal(env):
    bans = await load_link_bans(env)
    await bans.add(env.bot.db, "https://bad.example/x", source="virustotal", score="14/94")
    msg = post(env, env.author, "free skins https://bad.example/x")
    await env.cog.on_message(msg)

    assert deleted(env) == [msg.id]  # at once: no settle()
    assert env.author.timeout.await_args.args[0].total_seconds() == QUARANTINE_MINUTES * 60
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)
    report = env.reports.send.await_args_list[0].kwargs
    assert "Security alert" in report["content"]
    detected = report["embed"].fields[0].value
    assert "banned_link" in detected and "(virustotal 14/94)" in detected
    assert "flagged as unsafe" in env.author.send.await_args.args[0]
    await settle(env)
    assert env.lookups == []


async def test_banned_host_covers_its_subdomains(env):
    bans = await load_link_bans(env)
    await bans.add(env.bot.db, "https://bad.example/x", source="moderator")
    msg = post(env, env.author, "https://login.bad.example/other")
    await env.cog.on_message(msg)
    assert deleted(env) == [msg.id]
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)


async def test_quoted_banned_link_is_high_not_quarantine(env):
    bans = await load_link_bans(env)
    await bans.add(env.bot.db, "https://bad.example/x", source="moderator")
    msg = post(env, env.author, "is `https://bad.example/x` a scam?")
    await env.cog.on_message(msg)
    assert deleted(env) == [msg.id]
    assert env.author.timeout.await_args.args[0].total_seconds() == 60 * 60  # HIGH
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)
    assert "banned link (quoted" in env.reports.send.await_args.kwargs["embed"].fields[0].value
    assert "without the link itself" in env.author.send.await_args.args[0]


async def test_edited_in_banned_link_is_caught(env):
    bans = await load_link_bans(env)
    await bans.add(env.bot.db, "https://bad.example/x", source="moderator")
    msg = fake_message(env.author, env.guild, env.general, "edited: https://bad.example/x")
    await env.cog.on_raw_message_edit(SimpleNamespace(message=msg))
    assert deleted(env) == [msg.id]
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)


async def test_flagged_link_is_banned_and_its_next_post_caught_at_once(env):
    bans = await load_link_bans(env)
    await env.cog.on_message(post(env, env.author, EVIL))
    await settle(env)
    assert len(env.lookups) == 1
    ban: Any = bans.find([EVIL])
    # the link only: one bad page says little about the rest of its site
    assert (ban.source, ban.score, ban.host_wide) == ("virustotal", "31/94", False)
    assert bans.find(["https://evil.example/elsewhere"]) is None
    row = await env.bot.db.fetchone("SELECT source, score FROM link_bans")
    assert row is not None and (row["source"], row["score"]) == ("virustotal", "31/94")

    other = member(env, 43)
    again = post(env, other, f"again {EVIL}", minutes=1)
    await env.cog.on_message(again)
    assert again.id in deleted(env)
    assert await quarantine.is_quarantined(env.bot.db, other.id)
    await settle(env)
    assert len(env.lookups) == 1  # no second lookup


async def test_without_the_linkbans_cog_flagged_links_still_act(env):
    assert env.cog.link_bans() is None
    await env.cog.on_message(post(env, env.author, EVIL))
    await settle(env)
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)
    assert await env.bot.db.fetchall("SELECT * FROM link_bans") == []


def make_staff(env) -> None:
    env.author.guild_permissions = discord.Permissions(administrator=True)


async def test_staff_posting_a_banned_link_is_reported_only(env):
    bans = await load_link_bans(env)
    await bans.add(env.bot.db, "https://bad.example/x", source="virustotal", score="14/94")
    make_staff(env)
    msg = post(env, env.author, "see https://bad.example/x")
    await env.cog.on_message(msg)

    assert_reported_only(env, env.author)  # at once: no settle()
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)
    report = env.reports.send.await_args.kwargs
    assert msg.jump_url in report["embed"].description
    detected = report["embed"].fields[0].value
    assert "staff posted a banned link: `https://bad[.]example/x` (virustotal 14/94)" in detected
    # stays up and still fixed, but its report keeps pointing at it
    env.bot.dispatch.assert_called_once_with(mod.CLEAN_MESSAGE, msg, flagged=True)
    await settle(env)
    assert env.lookups == []  # banned: never looked up


async def test_staff_editing_in_a_banned_link_is_reported_only(env):
    bans = await load_link_bans(env)
    await bans.add(env.bot.db, "https://bad.example/x", source="moderator")
    make_staff(env)
    msg = fake_message(env.author, env.guild, env.general, "edited: bad.example")
    await env.cog.on_raw_message_edit(SimpleNamespace(message=msg))
    assert_reported_only(env, env.author)
    assert (
        "staff posted a banned link" in env.reports.send.await_args.kwargs["embed"].fields[0].value
    )


async def test_staff_link_flagged_by_virustotal_is_banned(env):
    bans = await load_link_bans(env)
    make_staff(env)
    await env.cog.on_message(post(env, env.author, EVIL))
    await settle(env)
    assert_reported_only(env, env.author)
    ban: Any = bans.find([EVIL])
    assert (ban.source, ban.score) == ("virustotal", "31/94")

    other = member(env, 43)  # a member posting it next: caught at once, as ever
    again = post(env, other, EVIL, minutes=1)
    await env.cog.on_message(again)
    assert deleted(env) == [again.id]
    assert await quarantine.is_quarantined(env.bot.db, other.id)


async def test_bare_mention_of_a_banned_site_is_high_not_quarantine(env):
    bans = await load_link_bans(env)
    await bans.add(env.bot.db, "https://bad.example/x", source="moderator")
    msg = post(env, env.author, "bad.example is down again")
    await env.cog.on_message(msg)
    assert deleted(env) == [msg.id]
    assert env.author.timeout.await_args.args[0].total_seconds() == 60 * 60  # HIGH
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)
    detected = env.reports.send.await_args.kwargs["embed"].fields[0].value
    assert "banned link (named, not a clickable link)" in detected


async def test_banned_site_inside_another_links_query_is_not_acted_on(env):
    bans = await load_link_bans(env)
    await bans.add(env.bot.db, "https://bad.example/x", source="moderator")
    msg = post(env, env.author, "https://ok.example/?ref=bad.example")
    await env.cog.on_message(msg)
    assert deleted(env) == []
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)
