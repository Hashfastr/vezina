"""Moderation cog + VirusTotal: a flagged link quarantines its poster, or is
deleted and reported (HIGH) when quoted or reposted."""

import asyncio
import copy
import dataclasses
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import httpx
import pytest

from tests import fakes
from tests.cogs.test_moderation import T0, WORDS, fake_interaction, fake_message, fan, staff
from tests.cogs.test_moderation import env as base_env  # noqa: F401 (fixture)
from tests.cogs.test_moderation_surfaces import clicked
from tests.fakes import fake_channel, fake_member
from vezina.cogs import linkbans as linkbans_cog
from vezina.cogs import moderation as mod
from vezina.config import Config
from vezina.linkfix import store as linkfix_store
from vezina.moderation import quarantine
from vezina.moderation import virustotal as vt
from vezina.moderation.actions import QUARANTINE_MINUTES
from vezina.moderation.detectors import Severity
from vezina.moderation.reports import create_report
from vezina.moderation.virustotal import RequestBudget, VirusTotalClient, url_id
from vezina.services.quiet_deletes import QuietDeletes

EVIL = "https://evil.example/login"
STATS = {"malicious": 25, "suspicious": 6, "harmless": 50, "undetected": 13}  # 31/94
CLEAN = {"harmless": 90}
VT_NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)  # the scanner's clock, not the wall clock


class Now:
    """The scanner's wall clock and its quota's day: VT_NOW until moved."""

    def __init__(self) -> None:
        self.at = VT_NOW

    def __call__(self) -> datetime:
        return self.at


def vt_answer(stats: dict[str, int]) -> dict[str, Any]:
    """VirusTotal's report of a URL, analysed at VT_NOW (fresh)."""
    analysed = int(VT_NOW.timestamp())
    attributes = {"last_analysis_stats": stats, "last_analysis_date": analysed}
    return {"data": {"attributes": attributes}}


@pytest.fixture
def env(base_env, tmp_path):  # noqa: F811
    config = Config()
    base_env.bot.config = dataclasses.replace(
        config,
        bot=dataclasses.replace(config.bot, db_path=str(tmp_path / "vezina.sqlite3")),
        virustotal=dataclasses.replace(
            config.virustotal, api_key="secret", member_lookups_per_hour=3
        ),
    )
    base_env.bot.quiet_deletes = QuietDeletes()
    # discord.py's message cache: what `post` posts (edited in place); a message
    # not in it isn't there to fetch either (deleted)
    base_env.bot.cached_messages = []
    base_env.general.fetch_message = AsyncMock(side_effect=fakes.not_found("Unknown Message"))
    base_env.guild.filesize_limit = 10 * 1024 * 1024
    base_env.guild.id = 1
    base_env.bot.get_guild = lambda guild_id: base_env.guild if guild_id == 1 else None
    cog: Any = mod.Moderation(base_env.bot, WORDS)  # built with the key set
    cog.fetcher = SimpleNamespace(head=AsyncMock(), download_all=AsyncMock(return_value=[]))
    base_env.cog = cog
    base_env.lookups = []
    base_env.down = False  # VirusTotal answers 500
    base_env.evil_ids = {url_id(EVIL)}  # the URLs VirusTotal flags, by their id

    def handler(request: httpx.Request) -> httpx.Response:
        base_env.lookups.append(request.url.path)
        if base_env.down:
            return httpx.Response(500)
        evil = request.url.path.rsplit("/", 1)[-1] in base_env.evil_ids
        return httpx.Response(200, json=vt_answer(STATS if evil else CLEAN))

    assert cog.link_scanner is not None
    base_env.now = now = Now()
    cog.link_scanner._now = now
    base_env.budget = RequestBudget(
        100,
        500,
        on_spent=cog.on_virustotal_quota_spent,
        today=lambda: now.at.date(),
    )
    cog.link_scanner.client = VirusTotalClient(
        "secret", base_env.budget, httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    return base_env


def member(env, member_id: int) -> Any:
    other = fan(member_id, created_at=T0 - timedelta(days=365))
    env.guild.members.append(other)
    return other


def post(env, author, content: str, minutes: float = 0, channel: Any = None) -> Any:
    """A message `author` posts (in #general), in the bot's message cache."""
    msg = fake_message(author, env.guild, channel or env.general, content)
    msg.created_at = T0 + timedelta(minutes=minutes)
    env.bot.cached_messages.append(msg)
    return msg


async def settle(env) -> None:
    assert env.cog.link_scanner is not None
    await env.cog.link_scanner.wait_idle()


def deleted(env) -> list[int]:
    return [c.args[0] for c in env.general.get_partial_message.call_args_list]


async def test_flagged_link_deletes_quarantines_and_alerts(env):
    msg = post(env, env.author, f"free skins {EVIL}")
    again = post(env, env.author, f"{EVIL} hurry")
    await env.cog.on_message(msg)
    await env.cog.on_message(again)
    env.bot.dispatch.assert_any_call(mod.CLEAN_MESSAGE, msg)  # up until VirusTotal answers
    assert env.cog.link_scanner is not None
    await env.cog.link_scanner.wait_idle()

    assert len(env.lookups) == 1  # both posts of the link: one lookup
    deleted = [c.args[0] for c in env.general.get_partial_message.call_args_list]
    assert sorted(deleted) == sorted([msg.id, again.id])
    assert env.bot.quiet_deletes.consume(msg.id)  # #mod-log doesn't repost it live
    assert env.author.timeout.await_args.args[0] == timedelta(minutes=QUARANTINE_MINUTES)
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)

    report = env.reports.send.await_args_list[0].kwargs
    assert report["content"].startswith("<@&500> 🚨 **Security alert**")
    detected = report["embed"].fields[0].value
    assert "malicious_link" in detected and "31/94" in detected
    assert "`https://evil[.]example/login`" in detected and "evil.example" not in detected

    dm = env.author.send.await_args.args[0]
    assert "flagged as unsafe" in dm and "not a punishment" in dm and "/feedback" in dm
    assert "evil" not in dm and "2FA" in dm


async def test_discord_attachment_is_looked_up_by_its_signed_link(env):
    file = "https://cdn.discordapp.com/attachments/1/2/notes.pdf"  # an .exe: dangerous_link
    expires = int((VT_NOW + timedelta(hours=20)).timestamp())
    signed = f"{file}?ex={expires:x}&is={expires - 86400:x}&hm=ab12"
    env.evil_ids = {url_id(signed)}
    msg = post(env, env.author, f"the notes {signed}")
    await env.cog.on_message(msg)
    await settle(env)
    assert env.lookups == [f"/api/v3/urls/{url_id(signed)}"]
    assert deleted(env) == [msg.id]
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)
    # judged and cached as the file (unsigned): a repost is caught without a request
    resigned = f"{file}?ex={expires + 60:x}&is={expires - 86340:x}&hm=cd34"
    await env.cog.on_message(post(env, member(env, 4242), f"try {resigned}"))
    await settle(env)
    assert len(env.lookups) == 1
    row = await env.bot.db.fetchone("SELECT url FROM link_scans")
    assert row["url"] == file


async def test_clean_and_skipped_links_stay_up(env):
    await env.cog.on_message(
        fake_message(env.author, env.guild, env.general, "https://ok.example/")
    )
    await env.cog.on_message(
        fake_message(env.author, env.guild, env.general, "https://www.nhl.com/scores")
    )
    assert env.cog.link_scanner is not None
    await env.cog.link_scanner.wait_idle()
    assert env.lookups == [f"/api/v3/urls/{url_id('https://ok.example/')}"]
    env.general.get_partial_message.assert_not_called()
    env.author.timeout.assert_not_awaited()


async def test_edited_in_link_is_checked(env):
    msg = post(env, env.author, f"edited: {EVIL}")
    await env.cog.on_raw_message_edit(SimpleNamespace(message=msg))
    assert env.cog.link_scanner is not None
    await env.cog.link_scanner.wait_idle()
    env.general.get_partial_message.assert_called_once_with(msg.id)
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)


def test_off_without_an_api_key(base_env):  # noqa: F811
    assert base_env.cog.link_scanner is None  # Config(): no [virustotal] api_key


@pytest.mark.parametrize(
    "content",
    [
        f"is `{EVIL}` a scam?",  # inline code
        f"careful:\n```\n{EVIL}\n```",  # code block
        "is hxxps://evil.example/login a scam?",  # defanged
    ],
)
async def test_quoted_link_is_deleted_and_reported_not_quarantined(env, content):
    msg = post(env, env.author, content)
    await env.cog.on_message(msg)
    await settle(env)
    assert deleted(env) == [msg.id]
    assert env.author.timeout.await_args.args[0] == timedelta(minutes=60)  # HIGH, not 28 days
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)
    report = env.reports.send.await_args.kwargs
    assert "Security alert" not in (report["content"] or "")
    assert "quoted" in report["embed"].fields[0].value
    dm = env.author.send.await_args.args[0]
    assert "without the link itself" in dm and "evil" not in dm


async def test_first_poster_and_spam_wave_quarantined_later_reposter_reported(env):
    wave, late = member(env, 43), member(env, 44)
    first = post(env, env.author, f"free skins {EVIL}")
    second = post(env, wave, f"{EVIL} free", minutes=5)  # same wave: hacked accounts
    third = post(env, late, f"is {EVIL} legit??", minutes=25)  # asks about it later
    for msg in (first, second, third):
        await env.cog.on_message(msg)
    await settle(env)

    assert sorted(deleted(env)) == sorted(m.id for m in (first, second, third))
    for quarantined in (env.author, wave):
        assert await quarantine.is_quarantined(env.bot.db, quarantined.id)
    assert not await quarantine.is_quarantined(env.bot.db, late.id)
    assert late.timeout.await_args.args[0] == timedelta(minutes=60)
    sent = env.reports.send.await_args_list
    reasons = [c.kwargs["embed"].fields[0].value for c in sent if "embed" in c.kwargs]
    assert sum("reposted over 10 min" in r for r in reasons) == 1


async def test_later_burst_post_from_the_cache_is_judged_by_the_first_post(env):
    await env.cog.on_message(post(env, env.author, EVIL))
    await settle(env)
    late, fresh = member(env, 43), member(env, 44)
    await env.cog.on_message(post(env, late, f"{EVIL}?", minutes=20))
    await env.cog.on_message(post(env, fresh, EVIL, minutes=200))  # a new burst
    await settle(env)
    assert len(env.lookups) == 1  # both answered by the cache
    assert not await quarantine.is_quarantined(env.bot.db, late.id)
    assert await quarantine.is_quarantined(env.bot.db, fresh.id)


def assert_reported_only(env, staff) -> dict[str, Any]:
    """A staff member's link: a LOW report, nothing deleted, muted or sent."""
    env.general.get_partial_message.assert_not_called()
    staff.timeout.assert_not_awaited()
    staff.send.assert_not_awaited()
    report = env.reports.send.await_args.kwargs
    assert report["content"] is None  # no @Moderator ping
    mentions = report["allowed_mentions"]
    assert not (mentions.everyone or mentions.users or mentions.roles)
    assert report["embed"].fields[1].value == "Reported only (no timeout)."
    return report


async def test_staff_link_flagged_by_virustotal_is_reported_only(env):
    env.author.guild_permissions = discord.Permissions(administrator=True)
    msg = post(env, env.author, f"look {EVIL}")
    await env.cog.on_message(msg)
    env.bot.dispatch.assert_called_once_with(mod.CLEAN_MESSAGE, msg)  # no detectors ran
    await settle(env)
    assert len(env.lookups) == 1  # staff links are checked too
    report = assert_reported_only(env, env.author)
    assert msg.jump_url in report["embed"].description
    detected = report["embed"].fields[0].value
    assert "staff link flagged by VirusTotal 31/94: `https://evil[.]example/login`" in detected
    assert "evil.example" not in detected
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)


async def test_staff_edited_in_link_is_checked_and_reported_only(env):
    env.author.guild_permissions = discord.Permissions(administrator=True)
    msg = post(env, env.author, f"edited: {EVIL}")
    await env.cog.on_raw_message_edit(SimpleNamespace(message=msg))
    await settle(env)
    assert len(env.lookups) == 1
    assert_reported_only(env, env.author)


async def test_staff_and_member_posting_one_flagged_link(env):
    staff = member(env, 43)
    staff.guild_permissions = discord.Permissions(manage_guild=True)
    from_staff = post(env, staff, f"careful {EVIL}")
    from_member = post(env, env.author, f"free skins {EVIL}", minutes=1)
    await env.cog.on_message(from_staff)
    await env.cog.on_message(from_member)
    await settle(env)
    assert deleted(env) == [from_member.id]  # the member's only
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)
    assert not await quarantine.is_quarantined(env.bot.db, staff.id)
    staff.timeout.assert_not_awaited()
    staff.send.assert_not_awaited()
    sent = env.reports.send.await_args_list
    reasons = [c.kwargs["embed"].fields[0].value for c in sent if "embed" in c.kwargs]
    assert sum("staff link flagged" in r for r in reasons) == 1


async def test_moderator_by_verdict_time_is_reported_only(env):
    msg = post(env, env.author, EVIL)
    await env.cog.on_message(msg)
    env.author.guild_permissions = discord.Permissions(administrator=True)  # promoted since
    await settle(env)
    assert_reported_only(env, env.author)


async def test_member_over_their_link_budget_gets_a_low_report(env):
    links = " ".join(f"https://site{i}.example/" for i in range(5))
    msg = post(env, env.author, links)
    await env.cog.on_message(msg)
    await settle(env)
    assert len(env.lookups) == 3  # member_lookups_per_hour
    report = env.reports.send.await_args.kwargs
    detected = report["embed"].fields[0].value
    assert "unchecked_links" in detected and "the rest deferred" in detected
    assert "2 link(s) over the member's VirusTotal requests (3 an hour, 50 a day)" in detected
    assert "link_flood" not in detected  # deferred, not given up
    assert report["content"] is None  # LOW: no ping
    env.general.get_partial_message.assert_not_called()
    env.author.timeout.assert_not_awaited()


async def test_links_past_a_message_s_cap_remove_the_message_with_a_warning(env):
    """Which links go unchecked is in the poster's hands (decoys on fresh
    hosts push the real one out): the message goes, as too_many_links."""
    links = " ".join(f"https://site{i}.example/" for i in range(vt.MESSAGE_LINKS_MAX + 5))
    msg = post(env, env.author, links)
    await env.cog.on_message(msg)
    await settle(env)
    assert len(env.lookups) == 3  # member_lookups_per_hour
    report = env.reports.send.await_args.kwargs
    detected = report["embed"].fields[0].value
    assert "link_flood" in detected
    assert "5 link(s) never checked on VirusTotal: over 20 new links in one message" in detected
    assert "unchecked_links" in detected and "17 link(s) over the member's" in detected
    pending = await env.bot.db.fetchone("SELECT COUNT(*) AS n FROM link_checks_pending")
    assert pending["n"] == vt.MESSAGE_LINKS_MAX - 3  # deferred; the 5 others given up
    assert deleted(env) == [msg.id]  # WARN: removed, the member warned
    assert env.bot.quiet_deletes.consume(msg.id)
    assert "more new links than can be checked at once" in env.author.send.await_args.args[0]
    assert report["content"] is None  # no ping
    env.author.timeout.assert_not_awaited()


async def test_staff_links_past_a_message_s_cap_are_reported_only(env):
    env.author.guild_permissions = discord.Permissions(administrator=True)
    links = " ".join(f"https://site{i}.example/" for i in range(vt.MESSAGE_LINKS_MAX + 5))
    await env.cog.on_message(post(env, env.author, links))
    await settle(env)
    report = assert_reported_only(env, env.author)
    assert "link_flood" in report["embed"].fields[0].value


async def deferred_count(env, member_id: int) -> int:
    row = await env.bot.db.fetchone(
        "SELECT COUNT(*) AS n FROM link_checks_pending WHERE charge_member = ?", (member_id,)
    )
    return row["n"]


async def test_quarantine_drops_the_member_s_deferred_link_checks(env):
    await defer_while_down(env, post(env, env.author, "https://later.example/x"))
    assert await deferred_count(env, env.author.id) == 1
    await env.cog.on_message(post(env, env.author, f"free skins {EVIL}"))
    await settle(env)
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)
    assert await deferred_count(env, env.author.id) == 0  # no more quota spent on them


async def test_ban_button_drops_the_member_s_deferred_link_checks(env):
    msg = post(env, env.author, "https://later.example/x")
    await defer_while_down(env, msg)
    assert await deferred_count(env, env.author.id) == 1
    env.bot.get_cog = lambda name: env.cog if name == mod.COG_NAME else None
    rid = await create_report(env.bot.db, env.author.id, Severity.LOW, "x", 1)
    banner = fake_interaction(env, staff(8, env.role, administrator=True))
    await mod.handle_report_action(banner, "ban", rid, env.author.id)
    env.guild.ban.assert_awaited_once()
    assert await deferred_count(env, env.author.id) == 0
    assert deleted(env) == [msg.id]  # no check covers it any more: deleted


async def test_spent_daily_quota_is_noted_in_mod_log(env, monkeypatch):
    lines: list[tuple[str, str]] = []
    monkeypatch.setattr(mod, "record", lambda bot, kind, line, **data: lines.append((kind, line)))
    env.budget.per_day = 1
    await env.cog.on_message(post(env, env.author, "https://ok.example/"))
    await env.cog.on_message(post(env, env.author, "https://ok2.example/"))
    await settle(env)
    assert len(env.lookups) == 1
    assert lines == [
        (
            "virustotal_quota",
            "⚠️ VirusTotal daily quota (1 requests) spent: "
            "link checks deferred until 2026-12-24 00:00 UTC",
        )
    ]


async def test_spent_monthly_quota_is_noted_in_mod_log(env, monkeypatch):
    lines: list[tuple[str, str]] = []
    monkeypatch.setattr(mod, "record", lambda bot, kind, line, **data: lines.append((kind, line)))
    env.budget.per_month = 1
    await env.cog.on_message(post(env, env.author, "https://ok.example/"))
    await env.cog.on_message(post(env, env.author, "https://ok2.example/"))
    await settle(env)
    assert len(env.lookups) == 1
    assert lines == [
        (
            "virustotal_quota",
            "⚠️ VirusTotal monthly quota (1 requests) spent: "
            "link checks deferred until 2027-01-01 00:00 UTC",
        )
    ]


async def test_flagged_link_is_logged_queued_flagged_and_acted_on(env, caplog):
    caplog.set_level(logging.INFO)
    msg = post(env, env.author, f"free skins {EVIL}")
    await env.cog.on_message(msg)
    await settle(env)
    poster = f"message {msg.id} in channel {env.general.id} by {env.author.id}"
    for line in (
        f"VirusTotal: queued https://evil[.]example/login ({poster}), 1 waiting",
        f"VirusTotal flagged 31/94 >= 10: https://evil[.]example/login posted by {poster}",
        f"VirusTotal flagged https://evil[.]example/login: member {env.author.id} "
        f"(message {msg.id}) -> quarantine",
    ):
        assert line in caplog.messages
    assert "evil.example" not in caplog.text and "secret" not in caplog.text


async def test_staff_links_are_logged_as_checked_report_only(env, caplog):
    caplog.set_level(logging.INFO)
    env.author.guild_permissions = discord.Permissions(administrator=True)
    msg = post(env, env.author, f"look {EVIL}")
    await env.cog.on_message(msg)
    await env.cog.on_raw_message_edit(SimpleNamespace(message=msg))  # its link preview
    await env.cog.on_message(post(env, env.author, "no links here"))
    await settle(env)
    assert len(env.lookups) == 1
    poster = f"message {msg.id} in channel {env.general.id} by {env.author.id}"
    line = f"VirusTotal: checking https://evil[.]example/login ({poster}): staff: report only"
    assert [m for m in caplog.messages if "staff: report only" in m] == [line]
    assert (
        f"VirusTotal flagged https://evil[.]example/login: member {env.author.id} "
        f"(message {msg.id}) -> reported only (staff)" in caplog.messages
    )
    assert not any("not checked" in m for m in caplog.messages)


async def test_bot_links_are_never_checked(env):
    bot_user = member(env, 43)
    bot_user.bot = True
    await env.cog.on_message(post(env, bot_user, EVIL))
    await env.cog.on_raw_message_edit(SimpleNamespace(message=post(env, bot_user, EVIL)))
    await settle(env)
    assert env.lookups == []
    env.reports.send.assert_not_awaited()
    env.bot.dispatch.assert_not_called()


def test_startup_says_whether_link_checks_are_on(env, caplog):
    caplog.set_level(logging.INFO)
    mod.Moderation(env.bot, WORDS)
    on = "VirusTotal link checks on (threshold 10 engines"
    assert any(m.startswith(on) for m in caplog.messages)
    env.bot.config = Config()
    mod.Moderation(env.bot, WORDS)
    assert "VirusTotal link checks off: no api key" in caplog.messages


async def defer_while_down(env, msg) -> None:
    """`msg` posted while VirusTotal fails: its check deferred, retried later."""
    env.down = True
    await env.cog.on_message(msg)
    await settle(env)
    assert deleted(env) == []  # stays up meanwhile
    env.down = False


async def retry_deferred(env) -> None:
    """Past the deferred check's retry time: it runs."""
    scanner: Any = env.cog.link_scanner
    env.now.at += vt.RETRY_FIRST + timedelta(minutes=1)
    scanner.resume()
    await settle(env)


async def test_spent_quota_defers_the_link_and_checks_it_after_the_reset(env, caplog):
    caplog.set_level(logging.INFO)
    env.budget.per_day = 1
    await env.cog.on_message(post(env, env.author, "https://ok.example/"))
    msg = post(env, env.author, f"free skins {EVIL}")
    await env.cog.on_message(msg)
    await settle(env)
    assert len(env.lookups) == 1 and deleted(env) == []
    poster = f"message {msg.id} in channel {env.general.id} by {env.author.id}"
    assert any(
        m.startswith(f"VirusTotal: deferred https://evil[.]example/login ({poster}) until ")
        and m.endswith(": VirusTotal quota spent")
        for m in caplog.messages
    )
    env.general.fetch_message = AsyncMock(return_value=msg)
    env.budget.per_day = 500  # a new day
    scanner: Any = env.cog.link_scanner
    env.now.at += timedelta(days=1, minutes=1)
    scanner.resume()
    await settle(env)
    assert len(env.lookups) == 2
    assert deleted(env) == [msg.id]
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)


async def test_deferred_flag_deletes_the_message_still_there_and_quarantines(env, caplog):
    caplog.set_level(logging.INFO)
    msg = post(env, env.author, f"free skins {EVIL}")
    await defer_while_down(env, msg)
    env.general.fetch_message = AsyncMock(return_value=msg)
    await retry_deferred(env)
    env.general.fetch_message.assert_awaited_once_with(msg.id)
    assert deleted(env) == [msg.id]
    assert env.author.timeout.await_args.args[0] == timedelta(minutes=QUARANTINE_MINUTES)
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)
    report = env.reports.send.await_args_list[0].kwargs
    assert report["content"].startswith("<@&500> 🚨 **Security alert**")
    assert (
        f"VirusTotal flagged https://evil[.]example/login: member {env.author.id} "
        f"(message {msg.id}) -> quarantine" in caplog.messages
    )
    assert "evil.example" not in caplog.text


async def test_deferred_flag_on_a_gone_message_bans_the_link_and_reports(env, caplog):
    caplog.set_level(logging.INFO)
    bans_cog = linkbans_cog.LinkBansCog(env.bot)
    await bans_cog.cog_load()
    cogs = {mod.COG_NAME: env.cog, linkbans_cog.COG_NAME: bans_cog}
    env.bot.get_cog = cogs.get
    msg = post(env, env.author, f"free skins {EVIL}")
    await defer_while_down(env, msg)
    env.general.fetch_message = AsyncMock(
        side_effect=discord.NotFound(MagicMock(status=404), "Unknown Message")
    )
    await retry_deferred(env)
    assert deleted(env) == []
    env.author.timeout.assert_not_awaited()
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)
    assert bans_cog.bans.find([EVIL]) is not None  # banned all the same
    report = env.reports.send.await_args.kwargs
    assert report.get("content") is None  # LOW: no ping
    detected = report["embed"].fields[0].value
    assert "already gone or the link edited out" in detected
    assert "`https://evil[.]example/login`" in detected and "evil.example" not in detected
    assert f"/1/{env.general.id}/{msg.id})" in report["embed"].description
    assert (
        f"VirusTotal flagged https://evil[.]example/login: member {env.author.id} "
        f"(message {msg.id}, gone) -> reported only" in caplog.messages
    )


def assert_gone_report(env) -> None:
    """Nothing deleted, no one muted: a LOW report on the message as gone."""
    assert deleted(env) == []
    env.author.timeout.assert_not_awaited()
    report = env.reports.send.await_args.kwargs
    assert report.get("content") is None  # LOW: no ping
    assert "already gone or the link edited out" in report["embed"].fields[0].value


async def test_deferred_flag_on_a_message_with_the_link_edited_out_is_gone(env, caplog):
    caplog.set_level(logging.INFO)
    msg = post(env, env.author, f"free skins {EVIL}")
    await defer_while_down(env, msg)
    edited = post(env, env.author, "never mind")
    edited.id = msg.id
    env.general.fetch_message = AsyncMock(return_value=edited)
    await retry_deferred(env)
    assert_gone_report(env)
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)
    assert any(
        m.endswith(
            f"message {msg.id} in channel {env.general.id} by {env.author.id}: link edited out"
        )
        for m in caplog.messages
    )


async def test_flag_on_a_message_with_the_link_edited_out_meanwhile_is_gone(env):
    msg = post(env, env.author, f"free skins {EVIL}")
    await env.cog.on_message(msg)
    msg.content = "never mind"  # the cached message, edited before the verdict
    await settle(env)
    assert len(env.lookups) == 1
    assert_gone_report(env)
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)


async def test_flag_on_a_redirect_still_carrying_the_link_acts(env):
    msg = post(env, env.author, f"free skins https://www.google.com/url?q={EVIL}")
    await env.cog.on_message(msg)
    await settle(env)
    assert deleted(env) == [msg.id]  # the nested link: still there, acted on
    env.author.timeout.assert_awaited()
    detected = env.reports.send.await_args.kwargs["embed"].fields[0].value
    assert "(inside another link)" in detected and "quoted" not in detected


async def test_flag_on_a_link_an_edit_added_then_took_out_is_gone(env):
    """discord.py hands an edit event a new message and edits the cached one
    in place: the link the edit added, and a later edit took out, is judged
    on the message as it reads now."""
    msg = post(env, env.author, "hello")
    edit = copy.copy(msg)
    edit.content = msg.content = f"hello {EVIL}"
    await env.cog.on_raw_message_edit(SimpleNamespace(message=edit))
    msg.content = "hello"  # edited out again before the verdict
    await settle(env)
    assert len(env.lookups) == 1
    assert_gone_report(env)
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)


async def test_flag_reads_a_message_out_of_the_cache_again(env):
    msg = post(env, env.author, f"free skins {EVIL}")
    await env.cog.on_message(msg)
    env.bot.cached_messages.clear()  # a busy server: no longer cached
    now = copy.copy(msg)
    now.content = "never mind"
    env.general.fetch_message = AsyncMock(return_value=now)
    await settle(env)
    env.general.fetch_message.assert_awaited_once_with(msg.id)
    assert_gone_report(env)


async def test_deferred_flag_on_a_message_the_link_fixer_reposted_acts_on_the_repost(env):
    """[links] mode = "repost": the fixer deleted the original and its webhook
    copy carries the link. Not gone: the copy is deleted, the poster acted on."""
    msg = post(env, env.author, f"free skins {EVIL}")
    await defer_while_down(env, msg)
    env.bot.cached_messages.clear()  # deleted by the fixer
    repost = fake_message(fake_member(9999, bot=True), env.guild, env.general, msg.content)
    await linkfix_store.add(env.bot.db, repost.id, msg.id, env.general.id, env.author.id)

    async def fetch(message_id: int) -> Any:
        if message_id == repost.id:
            return repost
        raise fakes.not_found("Unknown Message")

    env.general.fetch_message = AsyncMock(side_effect=fetch)
    await retry_deferred(env)
    assert deleted(env) == [repost.id]
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)
    report = env.reports.send.await_args_list[0].kwargs
    assert report["content"].startswith("<@&500> 🚨 **Security alert**")
    assert "already gone" not in report["embed"].fields[0].value


async def test_flag_on_a_link_edited_out_deletes_the_link_fixer_s_reply(env):
    """[links] mode = "reply": the fixer's reply still shows the link the
    member edited out of their message: deleted with the gone post's report."""
    msg = post(env, env.author, f"free skins {EVIL}")
    reply = 31337
    await linkfix_store.add(env.bot.db, reply, msg.id, env.general.id, env.author.id)
    await env.cog.on_message(msg)
    msg.content = "never mind"
    await settle(env)
    assert deleted(env) == [reply]
    assert env.bot.quiet_deletes.consume(reply)  # the report covers it
    env.author.timeout.assert_not_awaited()
    report = env.reports.send.await_args.kwargs
    assert "already gone or the link edited out" in report["embed"].fields[0].value


def upload(name: str) -> Any:
    """An uploaded file `name` as Discord links it (signed, live past VT_NOW)."""
    expires = int((VT_NOW + timedelta(hours=20)).timestamp())
    link = f"https://cdn.discordapp.com/attachments/1/2/{name}"
    signature = f"ex={expires:x}&is={expires - 86400:x}&hm=ab&"
    return SimpleNamespace(filename=name, url=f"{link}?{signature}")


async def test_an_uploaded_document_is_checked_like_its_link(env):
    pdf, image = upload("invoice.pdf"), upload("cat.png")
    env.evil_ids = {url_id(pdf.url)}
    msg = post(env, env.author, "the invoice")
    msg.attachments = [pdf, image]
    await env.cog.on_message(msg)
    await settle(env)
    assert env.lookups == [f"/api/v3/urls/{url_id(pdf.url)}"]  # by its signed link; no image
    assert deleted(env) == [msg.id]
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)  # uploaded: live


async def test_an_edit_does_not_check_the_uploaded_files_again(env):
    msg = post(env, env.author, "the notes")
    msg.attachments = [upload("notes.html")]
    await env.cog.on_message(msg)
    await settle(env)
    assert len(env.lookups) == 1  # clean: never cached (VirusTotal may have had an error page)
    edit = copy.copy(msg)
    edit.content = msg.content = "the notes (fixed typo)"
    await env.cog.on_raw_message_edit(SimpleNamespace(message=edit))
    await settle(env)
    assert len(env.lookups) == 1  # an edit can't add a file


async def test_deferred_flag_in_an_archived_thread_fetches_the_thread(env):
    msg = post(env, env.author, f"free skins {EVIL}")
    thread: Any = fake_channel("archived", cls=discord.Thread, channel_id=77)  # type: ignore[arg-type]
    msg.channel = thread
    await defer_while_down(env, msg)
    thread.fetch_message = AsyncMock(return_value=msg)
    env.bot.fetch_channel = AsyncMock(return_value=thread)  # not cached: archived
    await retry_deferred(env)
    env.bot.fetch_channel.assert_awaited_once_with(77)
    thread.get_partial_message.assert_called_once_with(msg.id)
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)


async def test_deferred_flag_in_a_deleted_thread_is_gone(env):
    msg = post(env, env.author, f"free skins {EVIL}")
    msg.channel = fake_channel("deleted", channel_id=78)
    await defer_while_down(env, msg)
    env.bot.fetch_channel = AsyncMock(
        side_effect=discord.NotFound(MagicMock(status=404), "Unknown Channel")
    )
    await retry_deferred(env)
    assert_gone_report(env)


async def test_unchecked_links_are_logged_by_url(env, caplog):
    caplog.set_level(logging.INFO)
    env.cog.link_scanner = None  # VirusTotal off
    msg = post(env, env.author, "see https://a.example/x")
    await env.cog.on_message(msg)
    poster = f"message {msg.id} in channel {env.general.id} by {env.author.id}"
    line = f"VirusTotal: not checking https://a[.]example/x ({poster}): VirusTotal off (no api key)"
    assert line in caplog.messages


async def test_links_waiting_at_shutdown_are_deferred(env):
    msg = post(env, env.author, f"free skins {EVIL}")
    await env.cog.on_message(msg)
    assert env.cog.link_scanner is not None
    await env.cog.link_scanner.close()  # before VirusTotal was asked
    assert env.lookups == []
    (posted,) = await vt.deferred_posts(env.bot.db, EVIL)
    assert (posted.guild_id, posted.channel_id, posted.message_id, posted.author_id) == (
        1,
        env.general.id,
        msg.id,
        env.author.id,
    )
    assert posted.posted_at == msg.created_at and not posted.staff


async def test_cog_load_resumes_deferred_checks_once_ready(env):
    msg = post(env, env.author, f"free skins {EVIL}")
    await defer_while_down(env, msg)
    env.general.fetch_message = AsyncMock(return_value=msg)
    scanner: Any = env.cog.link_scanner
    env.now.at += vt.RETRY_FIRST + timedelta(minutes=1)
    restarted = mod.Moderation(env.bot, WORDS)  # a restart: a new scanner, same database
    assert restarted.link_scanner is not None
    restarted.link_scanner.client = scanner.client
    restarted.link_scanner._now = env.now
    env.bot.wait_until_ready = AsyncMock()
    await restarted.cog_load()
    restarted.prune.cancel()
    restarted.renew_quarantines.cancel()
    assert restarted.resume_links is not None
    await restarted.resume_links
    env.bot.wait_until_ready.assert_awaited()
    await restarted.link_scanner.wait_idle()
    assert deleted(env) == [msg.id]
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)


async def load_link_bans(env) -> Any:
    """The LinkBans cog loaded beside Moderation; its bans."""
    bans_cog = linkbans_cog.LinkBansCog(env.bot)
    await bans_cog.cog_load()
    cogs = {mod.COG_NAME: env.cog, linkbans_cog.COG_NAME: bans_cog}
    env.bot.get_cog = cogs.get
    return bans_cog.bans


async def test_unbanned_link_is_never_looked_up_again(env, caplog):
    caplog.set_level(logging.INFO)
    bans = await load_link_bans(env)
    await bans.add(env.bot.db, EVIL, source="virustotal", score="31/94")
    await bans.remove(env.bot.db, EVIL, by=11)
    msg = post(env, env.author, f"free skins {EVIL}")
    await env.cog.on_message(msg)
    await settle(env)
    assert env.lookups == []
    assert deleted(env) == [] and env.reports.send.await_count == 0
    assert any("unbanned by a moderator" in m for m in caplog.messages)


async def test_unbanned_link_flagged_anyway_is_reported_only_not_banned(env):
    bans = await load_link_bans(env)
    await bans.add(env.bot.db, EVIL, source="virustotal", score="31/94")
    await bans.remove(env.bot.db, EVIL, by=11)  # while a check of it is under way
    msg = post(env, env.author, f"free skins {EVIL}")
    await env.cog.on_malicious_link(EVIL, vt.Score(25, 6, 50, 13), [msg])
    assert deleted(env) == []
    env.author.timeout.assert_not_awaited()
    assert not await quarantine.is_quarantined(env.bot.db, env.author.id)
    assert bans.find([EVIL]) is None  # not banned again
    report = env.reports.send.await_args.kwargs
    assert report["content"] is None  # LOW: no ping
    detected = report["embed"].fields[0].value
    assert "but unbanned by a moderator (/linkban remove)" in detected
    assert "`https://evil[.]example/login`" in detected and "evil.example" not in detected


def gated_virustotal(env, answer: Any) -> asyncio.Event:
    """VirusTotal answering `answer(request)` (a Response), each request
    waiting for the returned gate."""
    gate = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        env.lookups.append(f"{request.method} {request.url.path}")
        await gate.wait()
        return answer(request)

    scanner: Any = env.cog.link_scanner
    scanner.client = VirusTotalClient(
        "secret", env.budget, httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    return gate


async def test_quarantine_deletes_the_member_s_links_no_longer_checked(env, monkeypatch):
    """A compromised account posts a malicious link and variants over its
    hourly requests (3): once quarantined, its variants' queued and deferred
    checks go and those messages are deleted (quietly, one #mod-log line);
    a link someone else posted too is still checked for them."""
    lines: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        mod, "record", lambda bot, kind, line, **data: lines.append((kind, line, data))
    )
    variants = [f"https://evil.example/notice{i}" for i in range(2, 6)]
    gate = gated_virustotal(
        env,
        lambda request: httpx.Response(
            200,
            json=vt_answer(STATS if request.url.path.endswith(url_id(EVIL)) else CLEAN),
        ),
    )
    other = member(env, 4242)
    first = post(env, env.author, f"free skins {EVIL}")
    swept = [post(env, env.author, f"hurry {url}") for url in variants]
    shared = post(env, other, f"is this real? {variants[0]}")  # joins the author's queued check
    for msg in (first, *swept, shared):
        await env.cog.on_message(msg)
    scanner: Any = env.cog.link_scanner
    while scanner._tasks:  # every link queued or deferred; the first lookup at the gate
        await asyncio.gather(*scanner._tasks)
    assert await deferred_count(env, env.author.id) == 2  # notice4, notice5: over the hour
    gate.set()
    await settle(env)

    assert await quarantine.is_quarantined(env.bot.db, env.author.id)
    # notice2 (someone else's post too) still checked: clean, both posts stay up
    assert env.lookups == [
        f"GET /api/v3/urls/{url_id(EVIL)}",
        f"GET /api/v3/urls/{url_id(variants[0])}",
    ]
    assert sorted(deleted(env)) == sorted([first.id, *(m.id for m in swept[1:])])
    assert all(env.bot.quiet_deletes.consume(m.id) for m in swept[1:])
    assert await deferred_count(env, env.author.id) == 0
    (_, line, data) = next(entry for entry in lines if entry[0] == "unchecked_links_deleted")
    assert line.startswith(f"🧹 3 message(s) of <@{env.author.id}> deleted")
    assert "evil[.]example/notice3" in line and "evil.example" not in line
    assert data["message_ids"] == sorted(m.id for m in swept[1:])
    assert sorted(data["links"]) == sorted(
        u.replace("evil.example", "evil[.]example") for u in variants[1:]
    )


async def test_one_quarantine_for_a_link_posted_in_two_channels_during_its_rescan(env):
    """rescan_flagged_after_days set: an old flagging result is redone; the
    compromised member posts it again in another channel meanwhile: both
    messages deleted, one quarantine."""
    config = env.bot.config
    env.bot.config = dataclasses.replace(
        config, virustotal=dataclasses.replace(config.virustotal, rescan_flagged_after_days=30)
    )
    cog: Any = mod.Moderation(env.bot, WORDS)
    env.cog = cog
    cog.fetcher = SimpleNamespace(head=AsyncMock(), download_all=AsyncMock(return_value=[]))
    assert cog.link_scanner is not None
    cog.link_scanner._now = env.now
    cog.link_scanner.poll_delays = (0.0,)
    old = int((VT_NOW - timedelta(days=40)).timestamp())

    polled = asyncio.Event()  # the rescan's poll was sent: the check is in flight
    gate = asyncio.Event()  # ... and answered

    async def handler(request: httpx.Request) -> httpx.Response:
        env.lookups.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            return httpx.Response(200, json={"data": {"id": "an-1"}})
        if "/analyses/" in request.url.path:
            polled.set()
            await gate.wait()
            attributes = {"status": "completed", "stats": STATS}
            return httpx.Response(200, json={"data": {"attributes": attributes}})
        attributes = {"last_analysis_stats": STATS, "last_analysis_date": old}
        return httpx.Response(200, json={"data": {"attributes": attributes}})

    cog.link_scanner.client = VirusTotalClient(
        "secret", env.budget, httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    elsewhere: Any = fake_channel("elsewhere", channel_id=11)
    env.guild.channels.append(elsewhere)
    here = post(env, env.author, f"free skins {EVIL}")
    await cog.on_message(here)
    await polled.wait()
    there = post(env, env.author, f"{EVIL} hurry", channel=elsewhere)
    await cog.on_message(there)
    while cog.link_scanner._tasks:
        await asyncio.gather(*cog.link_scanner._tasks)
    assert cog.link_scanner._waiting[EVIL] == [here, there]  # joined the rescan
    gate.set()
    await settle(env)

    assert env.lookups == [
        f"GET /api/v3/urls/{url_id(EVIL)}",
        "POST /api/v3/urls",
        "GET /api/v3/analyses/an-1",
    ]
    assert deleted(env) == [here.id]
    elsewhere.get_partial_message.assert_called_once_with(there.id)
    env.author.timeout.assert_awaited_once()
    assert await quarantine.is_quarantined(env.bot.db, env.author.id)
    alerts = [
        c.kwargs
        for c in env.reports.send.await_args_list
        if (c.kwargs.get("content") or "").find("Security alert") >= 0
    ]
    assert len(alerts) == 1


async def test_a_check_given_up_for_good_is_noted_in_mod_log(env, monkeypatch):
    """VirusTotal never answers (a revoked key, say): past DEFERRED_MAX_AGE the
    check is given up; its message stays up, so #mod-log jumps to it."""
    lines: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        mod, "record", lambda bot, kind, line, **data: lines.append((kind, line, data))
    )
    msg = post(env, env.author, f"free skins {EVIL}")
    await defer_while_down(env, msg)
    env.down = True
    env.now.at += vt.DEFERRED_MAX_AGE + timedelta(minutes=1)
    scanner: Any = env.cog.link_scanner
    scanner.resume()
    await settle(env)
    assert await vt.deferred_posts(env.bot.db, EVIL) == []
    assert deleted(env) == []
    (_, line, data) = next(entry for entry in lines if entry[0] == "virustotal_given_up")
    assert line == (
        "⚠️ VirusTotal gave up on 1 link(s), never checked (deferred over 7 days, last: no "
        "verdict): `https://evil[.]example/login`; 1 message(s) left up: "
        f"https://discord.com/channels/1/{env.general.id}/{msg.id}"
    )
    assert data["message_ids"] == [msg.id] and data["user_ids"] == [env.author.id]
    assert "evil.example" not in line


async def test_a_refused_api_key_is_noted_in_mod_log_once(env, monkeypatch):
    lines: list[tuple[str, str]] = []
    monkeypatch.setattr(mod, "record", lambda bot, kind, line, **data: lines.append((kind, line)))
    cog = mod.Moderation(env.bot, WORDS)  # its own client, as built from the config
    assert cog.link_scanner is not None
    client: Any = cog.link_scanner.client
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    client.budget = env.budget
    await client.lookup(EVIL)
    await client.lookup(EVIL)
    assert lines == [
        (
            "virustotal_key",
            "⚠️ VirusTotal refused the API key (HTTP 401): links aren't checked until "
            "`[virustotal] api_key` is fixed",
        )
    ]


async def test_moderation_tells_which_messages_wait_for_a_verdict(env):
    gate = gated_virustotal(env, lambda request: httpx.Response(200, json=vt_answer(CLEAN)))
    msg = post(env, env.author, "https://ok.example/")
    plain = post(env, env.author, "no links")
    await env.cog.on_message(msg)
    await env.cog.on_message(plain)
    assert await env.cog.links_unchecked([msg.id, plain.id]) == {msg.id}
    gate.set()
    await settle(env)
    assert await env.cog.links_unchecked([msg.id, plain.id]) == set()
    env.cog.link_scanner = None  # VirusTotal off: nothing waits
    assert await env.cog.links_unchecked([msg.id]) == set()


async def test_flagged_link_in_an_app_reply_blamed_on_its_clicker_is_reported_only(env):
    """A user-installed app's reply to a click, its app's user unknown: the
    clicker stands in but didn't write it, so a flagged link in it never
    quarantines them (LOW report)."""
    clicker = member(env, 60)
    reply = post(env, clicker, f"claim here {EVIL}")
    reply.interaction_metadata, reply.embeds = clicked(60, None), []
    await env.cog.on_malicious_link(EVIL, vt.Score(25, 6, 50, 13), [reply])
    clicker.timeout.assert_not_awaited()
    assert not await quarantine.is_quarantined(env.bot.db, 60)
    assert deleted(env) == []
    report = env.reports.send.await_args.kwargs
    assert report["content"] is None  # LOW: no ping
    assert mod.CLICKED_APP_REPLY in report["embed"].fields[0].value
