from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import FakeTarget, fake_interaction, member
from vezina.cogs import team_actions as cog_mod
from vezina.config import Config
from vezina.nhl.teams import team
from vezina.teammods import store

TOR = "Toronto Maple Leafs"
NO_PINGS = discord.AllowedMentions.none().to_dict()


@pytest.fixture
async def env(db):
    category = FakeTarget(TOR)
    general = FakeTarget("maple-leafs-general", category=category)
    feed = FakeTarget("maple-leafs-feed", category=category)
    category.channels = [general, feed]
    outside = FakeTarget("hockey-general", category=SimpleNamespace(name="Hockey"))
    reports = FakeTarget("mod-reports")
    members = {
        1: member(1, TOR),  # team mod
        2: member(2, TOR),  # regular fan
        3: member(3, "Moderator"),  # server mod
        4: member(4, TOR, bot=True),
        6: member(6, TOR),  # another team mod
    }
    guild = SimpleNamespace(
        categories=[category], text_channels=[general, reports], get_member=members.get
    )
    await store.add_team_mod(db, 1, "TOR")
    await store.add_team_mod(db, 6, "TOR")
    bot: Any = SimpleNamespace(
        db=db,
        config=Config(),
        guilds=[guild],
        get_guild=lambda _id: guild,
        fetch_user=AsyncMock(side_effect=lambda uid: SimpleNamespace(id=uid)),
    )
    return SimpleNamespace(
        cog=cog_mod.TeamActions(bot),
        bot=bot,
        db=db,
        guild=guild,
        category=category,
        general=general,
        outside=outside,
        reports=reports,
        members=members,
    )


def interaction(env, uid, channel=None):
    return fake_interaction(user=env.members[uid], guild=env.guild, channel=channel or env.general)


def denied(inter):
    return inter.response.send_message.await_args.args[0]


def done(inter):
    return inter.followup.send.await_args.args[0]


def targets(env):
    return [env.category, *env.category.channels]


async def backdate(env, user_id, team="TOR"):
    """Make an existing mute due (set_mute can't shorten one)."""
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    sql = "UPDATE team_mutes SET expires_at = ? WHERE team = ? AND user_id = ?"
    await env.db.execute(sql, (past, team, user_id))


async def mute(env, invoker, target, minutes=10, channel=None):
    inter = interaction(env, invoker, channel)
    await env.cog.mute.callback(env.cog, inter, env.members[target], minutes, "spam")
    return inter


def test_setup_step_registered_after_team_mod_restore():
    from vezina.cogs.teammods import TeamMods

    (mine,) = cog_mod.TeamActions.setup_steps
    assert mine == (50, cog_mod.restore_mutes_step)
    assert TeamMods.setup_steps[0][0] < mine[0]


async def test_mute_merges_overwrites_logs_and_records(env):
    env.general.overwrites[2] = discord.PermissionOverwrite(view_channel=True)
    inter = await mute(env, 1, 2)
    assert "Muted" in done(inter)
    for target in targets(env):
        assert target.overwrites[2].send_messages is False
        assert target.overwrites[2].add_reactions is False
    assert env.general.overwrites[2].view_channel is True
    row = await store.get_mute(env.db, "TOR", 2)
    assert row is not None
    expires = datetime.fromisoformat(row.expires_at)
    assert timedelta(minutes=9) < expires - datetime.now(UTC) <= timedelta(minutes=10)
    notice, mentions = env.general.sent[0]
    assert "<@2>" in notice and mentions.to_dict() == NO_PINGS
    log_line, mentions = env.reports.sent[0]
    assert "<@1> muted <@2>" in log_line and "spam" in log_line
    assert mentions.to_dict() == NO_PINGS


async def test_server_mod_can_mute_team_mod(env):
    inter = await mute(env, 3, 6)
    assert "Muted" in done(inter)


@pytest.mark.parametrize(
    ("invoker", "target", "expected"),
    [
        (2, 1, "Only this team's moderators"),  # non-mod
        (1, 6, "Team moderators can't mute each other"),
        (1, 3, "Server moderators"),
        (1, 4, "Bots"),
        (1, 1, "yourself"),
    ],
)
async def test_mute_refused(env, invoker, target, expected):
    inter = await mute(env, invoker, target)
    assert expected in denied(inter)
    assert await store.all_mutes(env.db) == []
    assert env.general.overwrites == {}


async def test_mute_outside_team_category_refused(env):
    inter = await mute(env, 3, 2, channel=env.outside)
    assert "team category" in denied(inter)
    assert await store.all_mutes(env.db) == []


async def test_unmute_strips_only_mute_flags(env):
    env.general.overwrites[2] = discord.PermissionOverwrite(view_channel=True)
    await mute(env, 1, 2)
    inter = interaction(env, 1)
    await env.cog.unmute.callback(env.cog, inter, env.members[2])
    assert env.general.overwrites[2] == discord.PermissionOverwrite(view_channel=True)
    assert 2 not in env.category.overwrites
    assert await store.get_mute(env.db, "TOR", 2) is None
    assert "Unmuted" in done(inter)


async def test_unmute_refused_for_non_mod(env):
    await mute(env, 1, 2)
    inter = interaction(env, 2)
    await env.cog.unmute.callback(env.cog, inter, env.members[2])
    assert "Only" in denied(inter)
    assert await store.get_mute(env.db, "TOR", 2) is not None


async def test_purge_filters_by_member(env):
    inter = interaction(env, 1)
    await env.cog.purge.callback(env.cog, inter, 50, env.members[2])
    kwargs = env.general.purge.await_args.kwargs
    assert kwargs["limit"] == 50
    check = kwargs["check"]
    assert check(SimpleNamespace(author=SimpleNamespace(id=2)))
    assert not check(SimpleNamespace(author=SimpleNamespace(id=3)))
    assert "Deleted 2" in done(inter)
    assert "purged 2 messages by <@2>" in env.reports.sent[0][0]


async def test_purge_refused_outside_team_category_and_for_non_mod(env):
    outside = interaction(env, 3, env.outside)
    await env.cog.purge.callback(env.cog, outside, 10, None)
    assert "team category" in denied(outside)
    fan = interaction(env, 2)
    await env.cog.purge.callback(env.cog, fan, 10, None)
    assert "Only" in denied(fan)
    env.general.purge.assert_not_awaited()


async def test_expire_loop_lifts_due_mutes_only(env):
    await mute(env, 1, 2)
    await backdate(env, 2)
    now = datetime.now(UTC)
    await store.set_mute(env.db, "TOR", 99, now - timedelta(seconds=1))  # member left
    await store.set_mute(env.db, "EDM", 3, now + timedelta(hours=1))
    await env.cog.expire_mutes.coro(env.cog)
    assert [(m.team, m.user_id) for m in await store.all_mutes(env.db)] == [("EDM", 3)]
    assert all(2 not in t.overwrites for t in targets(env))
    assert any("expired" in line for line, _ in env.reports.sent)


async def test_expire_loop_keeps_row_on_http_error(env):
    await store.set_mute(env.db, "TOR", 2, datetime.now(UTC) - timedelta(seconds=1))
    await cog_mod.set_muted(env.guild, team("TOR"), env.guild.get_member(2), muted=True)
    env.category.set_permissions = AsyncMock(
        side_effect=discord.Forbidden(MagicMock(status=403), "no")
    )
    await env.cog.expire_mutes.coro(env.cog)
    assert await store.get_mute(env.db, "TOR", 2) is not None


async def test_expire_loop_without_guild_is_noop(env):
    await store.set_mute(env.db, "TOR", 2, datetime.now(UTC) - timedelta(seconds=1))
    env.bot.guilds = []
    await env.cog.expire_mutes.coro(env.cog)
    assert await store.get_mute(env.db, "TOR", 2) is not None


async def test_expire_tolerates_missing_channel(env):
    await mute(env, 1, 2)
    env.general.set_permissions = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), ""))
    await backdate(env, 2)
    await env.cog.expire_mutes.coro(env.cog)
    assert await store.get_mute(env.db, "TOR", 2) is None
    assert 2 not in env.category.overwrites


async def test_restore_mutes_step(env):
    now = datetime.now(UTC)
    await store.set_mute(env.db, "TOR", 2, now + timedelta(hours=1))
    await store.set_mute(env.db, "TOR", 6, now - timedelta(hours=1))  # expired
    await store.set_mute(env.db, "TOR", 99, now + timedelta(hours=1))  # left
    assert await cog_mod.restore_mutes_step(env.bot, env.guild) == "Team mutes restored: 1"
    assert env.general.overwrites[2].send_messages is False
    assert 6 not in env.general.overwrites
    assert (
        await cog_mod.restore_mutes_step(env.bot, SimpleNamespace(get_member=lambda _: None))
        is None
    )


async def test_mute_already_in_place_makes_no_request(env, monkeypatch):
    member = env.guild.get_member(2)
    await cog_mod.set_muted(env.guild, team("TOR"), member, muted=True)
    calls = AsyncMock()
    for target in cog_mod.team_channels(env.guild, team("TOR")):
        monkeypatch.setattr(target, "set_permissions", calls)
    await cog_mod.set_muted(env.guild, team("TOR"), member, muted=True)
    await cog_mod.set_muted(env.guild, team("TOR"), env.guild.get_member(3), muted=False)
    calls.assert_not_awaited()


async def test_team_mod_who_switched_teams_is_refused(env):
    env.members[1].roles = [SimpleNamespace(name="Edmonton Oilers")]  # still in team_mods
    inter = await mute(env, 1, 2)
    assert "Only" in denied(inter)
    assert await store.all_mutes(env.db) == []


async def test_cross_team_mod_acts_without_the_team_role(env):
    """A cross-team appointment (fan_bound=0) needs no team role; a fan-bound
    row in the same state is refused (above)."""
    env.members[7] = member(7, "Edmonton Oilers")
    await store.add_team_mod(env.db, 7, "TOR", fan_bound=False)
    inter = await mute(env, 7, 2)
    assert "Muted" in done(inter)
    assert await store.get_mute(env.db, "TOR", 2) is not None


async def test_cross_team_mod_is_protected_like_a_team_mod(env):
    env.members[7] = member(7, "Edmonton Oilers")
    await store.add_team_mod(env.db, 7, "TOR", fan_bound=False)
    inter = await mute(env, 1, 7)
    assert "can't mute each other" in denied(inter)
    assert await store.all_mutes(env.db) == []


async def test_team_mod_cannot_unmute_self_or_server_mod_target(env):
    await mute(env, 3, 1)  # server mod mutes team mod 1
    inter = interaction(env, 1)
    await env.cog.unmute.callback(env.cog, inter, env.members[1])
    assert "yourself" in denied(inter)
    assert await store.get_mute(env.db, "TOR", 1) is not None

    await mute(env, 3, 2)  # 2 gains the server-mod role while muted
    env.members[2].roles = [SimpleNamespace(name="Moderator")]
    inter = interaction(env, 1)
    await env.cog.unmute.callback(env.cog, inter, env.members[2])
    assert "Server moderators" in denied(inter)
    assert await store.get_mute(env.db, "TOR", 2) is not None


@pytest.mark.parametrize("target", [1, 6, 4])  # self, another team mod, a bot
async def test_team_mod_may_purge_filtered_by_any_non_server_mod(env, target):
    inter = interaction(env, 1)
    await env.cog.purge.callback(env.cog, inter, 20, env.members[target])
    inter.response.send_message.assert_not_awaited()
    env.general.purge.assert_awaited_once()
    assert "Deleted 2" in done(inter)


async def test_team_mod_purge_filtered_by_server_mod_refused_clearly(env):
    inter = interaction(env, 1)
    await env.cog.purge.callback(env.cog, inter, 20, env.members[3])
    assert denied(inter) == "Team moderators can't delete server moderators' messages."
    env.general.purge.assert_not_awaited()
    server = interaction(env, 3)
    await env.cog.purge.callback(env.cog, server, 20, env.members[3])  # server mods may
    env.general.purge.assert_awaited_once()


async def test_team_mod_purge_spares_server_mod_messages(env):
    def author(uid, *roles):
        m = MagicMock(spec=discord.Member)
        m.id = uid
        m.roles = [SimpleNamespace(name=r) for r in roles]
        m.guild_permissions = SimpleNamespace(manage_guild=False)
        return m

    inter = interaction(env, 1)
    await env.cog.purge.callback(env.cog, inter, 50, None)
    check = env.general.purge.await_args.kwargs["check"]
    assert check(SimpleNamespace(author=author(2, TOR)))
    assert not check(SimpleNamespace(author=author(3, "Moderator")))

    env.general.purge.reset_mock()
    await env.cog.purge.callback(env.cog, interaction(env, 3), 50, None)
    check = env.general.purge.await_args.kwargs["check"]
    assert check(SimpleNamespace(author=author(3, "Moderator")))  # server mods may


async def test_expiry_strips_overwrites_of_member_who_left(env):
    await mute(env, 1, 2)
    del env.members[2]  # left the server; their overwrites stay on the channels
    env.bot.fetch_user = AsyncMock(return_value=SimpleNamespace(id=2))
    await backdate(env, 2)
    await env.cog.expire_mutes.coro(env.cog)
    assert all(2 not in t.overwrites for t in targets(env))
    assert await store.get_mute(env.db, "TOR", 2) is None


async def test_expiry_for_deleted_account_drops_row(env):
    env.bot.fetch_user = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone"))
    await store.set_mute(env.db, "TOR", 99, datetime.now(UTC) - timedelta(seconds=1))
    await env.cog.expire_mutes.coro(env.cog)
    assert await store.get_mute(env.db, "TOR", 99) is None


async def test_team_mod_cannot_lift_server_mod_mute(env):
    await mute(env, 3, 2, minutes=10080)  # server mod, 7 days
    first = await store.get_mute(env.db, "TOR", 2)
    assert first is not None
    week = first.expires_at
    inter = await mute(env, 1, 2, minutes=1)  # team mod re-mutes: can't shorten it
    current = await store.get_mute(env.db, "TOR", 2)
    assert current is not None and current.by_server_mod
    assert current.expires_at == week
    expected = f"<t:{int(datetime.fromisoformat(week).timestamp())}:R>"
    assert expected in done(inter)
    inter = interaction(env, 1)
    await env.cog.unmute.callback(env.cog, inter, env.members[2])
    assert "server moderator" in denied(inter)
    assert await store.get_mute(env.db, "TOR", 2) is not None

    inter = interaction(env, 3)
    await env.cog.unmute.callback(env.cog, inter, env.members[2])
    assert "Unmuted" in done(inter)


async def test_lifting_team_mute_keeps_skrum_mute(env):
    from vezina.skrum import store as skrum_store

    await mute(env, 1, 2)
    later = datetime.now(UTC) + timedelta(hours=1)
    await skrum_store.set_mute(env.db, env.general.id, 2, later)  # /skrum in the team channel
    await env.cog.unmute.callback(env.cog, interaction(env, 1), env.members[2])
    assert env.general.overwrites[2].send_messages is False  # still skrum-muted there
    assert 2 not in env.category.overwrites


async def test_mute_refused_part_way_is_still_recorded_and_lifted(env):
    """Denies already applied when Discord refuses a later channel must not outlive
    the mute: the row is stored first, so the expiry loop strips them."""
    env.category.channels[1].set_permissions = AsyncMock(
        side_effect=discord.Forbidden(MagicMock(status=403), "no")
    )
    with pytest.raises(discord.Forbidden):
        await mute(env, 1, 2)
    assert env.category.overwrites[2].send_messages is False  # applied before the refusal
    assert await store.get_mute(env.db, "TOR", 2) is not None
    await backdate(env, 2)
    await env.cog.expire_mutes.coro(env.cog)
    assert 2 not in env.category.overwrites and 2 not in env.general.overwrites
    assert await store.get_mute(env.db, "TOR", 2) is None


async def test_team_mod_cannot_act_in_another_teams_category(env):
    edm = FakeTarget("Edmonton Oilers")
    edm_general = FakeTarget("oilers-general", category=edm)
    edm.channels = [edm_general]
    env.members[2].roles.append(SimpleNamespace(name="Edmonton Oilers"))
    inter = await mute(env, 1, 2, channel=edm_general)  # a Leafs moderator
    assert "Only this team's moderators" in denied(inter)
    assert await store.all_mutes(env.db) == []
    purge = interaction(env, 1, edm_general)
    await env.cog.purge.callback(env.cog, purge, 10, None)
    assert "Only this team's moderators" in denied(purge)
    edm_general.purge.assert_not_awaited()


async def test_mute_reason_is_logged_on_one_line_without_clickable_links(env):
    """vezina-9nf.37: #mod-log shows it under the bot's name."""
    inter = interaction(env, 1)
    reason = "spam at [free nitro](https://evil.example)\nreally"
    await env.cog.mute.callback(env.cog, inter, env.members[2], 10, reason)
    log_line, _ = env.reports.sent[0]
    shown = "spam at free nitro (https\\[:\\]//evil\\[.\\]example) really"
    assert log_line.endswith(f"for 10 min: {shown}")
