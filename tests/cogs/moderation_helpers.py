"""Helpers of the moderation cog's test modules; their fixtures are in
conftest.py (`moderation_env`, and `vt_env` with VirusTotal on)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import discord

from tests import fakes
from tests.fakes import fake_member
from vezina.cogs import linkbans as linkbans_cog
from vezina.cogs import moderation as mod
from vezina.moderation.wordlists import Wordlists

T0 = datetime(2026, 11, 1, 20, 0, tzinfo=UTC)
WORDS = Wordlists(
    severe=frozenset({"badword"}), report=frozenset({"meh"}), phishing_domains=frozenset()
)

_ids = iter(range(1000, 100_000))


async def report_field(db, report_id, field):
    report = await db.fetchone("SELECT * FROM mod_reports WHERE id = ?", (report_id,))
    assert report is not None
    return report[field]


def fan(member_id: int = 42, **kwargs: Any) -> Any:
    """A member (`fake_member`) as discord.py has one not timed out, without a
    nickname: shown by their global display name."""
    member = fake_member(member_id, **kwargs)
    member.timed_out_until, member.nick, member.display_name = None, None, f"fan{member_id}"
    return member


def fake_message(author, guild, channel, content="hello", files=()) -> Any:
    return SimpleNamespace(
        id=next(_ids),
        author=author,
        guild=guild,
        channel=channel,
        content=content,
        attachments=[SimpleNamespace(filename=f) for f in files],
        created_at=T0,
        jump_url="https://discord.com/channels/1/2/3",
    )


def staff(uid, role, top=10, **perms):
    return fake_member(uid, roles=[role], perms=discord.Permissions(**perms), top=top)


def fake_interaction(env, clicker, embeds=None) -> Any:
    return fakes.fake_interaction(
        client=env.bot,
        guild=env.guild,
        user=clicker,
        message=SimpleNamespace(embeds=embeds if embeds is not None else [discord.Embed()]),
    )


def metadata(
    user_id: int,
    *,
    guild_installed: bool = False,
    kind: discord.InteractionType = discord.InteractionType.application_command,
    owners: dict[int, int] | None = None,
) -> Any:
    """`MessageInteractionMetadata`: `user_id` triggered it (ran the command,
    clicked the button); `owners` (authorizing_integration_owners): by default
    `user_id`'s own install, as for a command."""
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        type=kind,
        _integration_owners={1: user_id} if owners is None else owners,
        is_guild_integration=lambda: guild_installed,
    )


def clicked(clicker_id: int, app_user_id: int | None) -> Any:
    """A component click by `clicker_id` on the message of `app_user_id`'s
    user-installed app (None: Discord didn't say whose)."""
    owners = {} if app_user_id is None else {1: app_user_id}
    return metadata(clicker_id, kind=discord.InteractionType.component, owners=owners)


# --- VirusTotal on (the vt_env fixture) ---

EVIL = "https://evil.example/login"
BET_PAGE = "https://bets.example.com"  # vt_env's [web] public_url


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


async def load_link_bans(env) -> Any:
    """The LinkBans cog loaded beside Moderation; its bans."""
    bans_cog = linkbans_cog.LinkBansCog(env.bot)
    await bans_cog.cog_load()
    cogs = {mod.COG_NAME: env.cog, linkbans_cog.COG_NAME: bans_cog}
    env.bot.get_cog = cogs.get
    return bans_cog.bans
