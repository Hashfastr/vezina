from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import discord
import pytest

from tests.fakes import FakeChannel, FakeMessage, member, role, stale_cache
from vezina.cogs import roles as roles_cog
from vezina.nhl.teams import TEAMS, team
from vezina.onboarding import store as profiles
from vezina.roles.selector import get_user_team, set_user_team
from vezina.services import pick_limit

CHANNEL_ID = 500
EAST_ID, WEST_ID = 1001, 1002


@dataclass(frozen=True)
class FakeEmoji:
    name: str
    id: int = 1

    def __str__(self) -> str:
        return f"<:{self.name}:{self.id}>"


def selector_channel(messages=()):
    return FakeChannel("team-select", CHANNEL_ID, messages=messages, first_id=2000)


def permissionless(r) -> Any:
    r.permissions = discord.Permissions.none()
    return r


def fake_guild(channel=None, members=()):
    emojis = [FakeEmoji(t.emoji_name, i) for i, t in enumerate(TEAMS)]
    channels = [channel] if channel else []
    return SimpleNamespace(
        id=1,
        emojis=emojis,
        roles=[permissionless(role(t.name)) for t in TEAMS],
        text_channels=channels,
        get_channel=lambda cid: next((c for c in channels if c.id == cid), None),
        get_member=lambda uid: next((m for m in members if m.id == uid), None),
    )


def fake_member(uid=7, bot=False):
    return member(uid, bot=bot, guild=SimpleNamespace(default_role=role("@everyone")))


def emoji(guild, abbrev):
    return next(e for e in guild.emojis if e.name == team(abbrev).emoji_name)


def test_registered_as_setup_step_after_emojis():
    assert (10, roles_cog.ensure_selector_messages) in roles_cog.Roles.setup_steps


async def test_ensure_posts_and_persists(db):
    channel = selector_channel()
    guild = fake_guild(channel)
    bot = SimpleNamespace(db=db)
    assert await roles_cog.ensure_selector_messages(bot, guild) == (
        "Team selector messages posted: 2"
    )
    east_id = int((await db.kv_get("team_select:east")).split(":")[1])
    east = channel.messages[east_id]
    assert east.embeds[0].title == "Eastern Conference"
    assert "<:nhl_tor:" in east.embeds[0].description
    assert east.add_reaction.await_count == 16
    assert (await db.kv_get("team_select:west")).startswith(f"{CHANNEL_ID}:")

    # second run: nothing reposted, nothing re-reacted
    assert await roles_cog.ensure_selector_messages(bot, guild) is None
    assert east.add_reaction.await_count == 16
    east.edit.assert_not_awaited()


async def test_ensure_reposts_deleted_message(db):
    channel = selector_channel()
    guild = fake_guild(channel)
    bot = SimpleNamespace(db=db)
    await roles_cog.ensure_selector_messages(bot, guild)
    old_west = await db.kv_get("team_select:west")
    del channel.messages[int(old_west.split(":")[1])]
    assert await roles_cog.ensure_selector_messages(bot, guild) == (
        "Team selector messages posted: 1"
    )
    assert await db.kv_get("team_select:west") != old_west


async def test_ensure_skips_an_archived_namesake(db):
    """After archiving #team-select and /setup, the selector goes to the live one."""
    archived = FakeChannel("team-select", 499, SimpleNamespace(name="Archive"))
    channel = selector_channel()
    guild = fake_guild(channel)
    guild.text_channels.insert(0, archived)
    await roles_cog.ensure_selector_messages(SimpleNamespace(db=db), guild)
    assert archived.sent == [] and len(channel.sent) == 2


async def test_ensure_without_channel(db):
    result = await roles_cog.ensure_selector_messages(SimpleNamespace(db=db), fake_guild())
    assert result is not None and "not found" in result


@pytest.fixture
async def env(db):
    east, west = FakeMessage(EAST_ID), FakeMessage(WEST_ID)
    channel = selector_channel([east, west])
    member = fake_member()
    guild = fake_guild(channel, [member])
    await db.kv_set("team_select:east", f"{CHANNEL_ID}:{EAST_ID}")
    await db.kv_set("team_select:west", f"{CHANNEL_ID}:{WEST_ID}")
    await profiles.complete_onboarding(db, member.id)
    bot: Any = SimpleNamespace(db=db, get_guild=lambda gid: guild)  # duck-typed Vezina
    cog = roles_cog.Roles(bot)
    return SimpleNamespace(cog=cog, db=db, guild=guild, member=member, east=east, west=west)


def payload(message_id, emoji, user_id=7, member=None):
    return SimpleNamespace(
        guild_id=1,
        channel_id=CHANNEL_ID,
        message_id=message_id,
        user_id=user_id,
        member=member,
        emoji=emoji,
    )


async def test_first_pick_adds_role_and_profile(env):
    await env.cog.on_raw_reaction_add(payload(EAST_ID, emoji(env.guild, "TOR")))
    env.member.add_roles.assert_awaited_once_with(
        role("Toronto Maple Leafs"), reason=roles_cog.REASON
    )
    env.member.remove_roles.assert_not_awaited()
    assert await get_user_team(env.db, 7) == "TOR"


async def test_switch_removes_old_role_and_reaction(env):
    await set_user_team(env.db, 7, "TOR")
    env.member.roles = [role("@everyone"), role("Fan"), role("Toronto Maple Leafs")]
    await env.cog.on_raw_reaction_add(payload(WEST_ID, emoji(env.guild, "EDM")))
    # two atomic requests, never a full role list (see the stale-cache test below)
    env.member.remove_roles.assert_awaited_once_with(
        role("Toronto Maple Leafs"), reason=roles_cog.REASON
    )
    env.member.add_roles.assert_awaited_once_with(role("Edmonton Oilers"), reason=roles_cog.REASON)
    env.member.edit.assert_not_awaited()
    assert env.member.roles == [role("@everyone"), role("Fan"), role("Edmonton Oilers")]
    env.east.remove_reaction.assert_awaited_once_with(emoji(env.guild, "TOR"), env.member)
    assert await get_user_team(env.db, 7) == "EDM"


async def test_unreact_current_clears_team(env):
    await set_user_team(env.db, 7, "TOR")
    env.member.roles = [role("Toronto Maple Leafs")]
    await env.cog.on_raw_reaction_remove(payload(EAST_ID, emoji(env.guild, "TOR")))
    env.member.remove_roles.assert_awaited_once_with(
        role("Toronto Maple Leafs"), reason=roles_cog.REASON
    )
    assert await get_user_team(env.db, 7) is None


async def test_unreact_other_is_noop(env):
    await set_user_team(env.db, 7, "EDM")
    await env.cog.on_raw_reaction_remove(payload(EAST_ID, emoji(env.guild, "TOR")))
    env.member.remove_roles.assert_not_awaited()
    env.member.add_roles.assert_not_awaited()
    assert await get_user_team(env.db, 7) == "EDM"


async def test_bot_and_other_messages_ignored(env):
    bot_member = fake_member(uid=99, bot=True)
    await env.cog.on_raw_reaction_add(payload(EAST_ID, emoji(env.guild, "TOR"), 99, bot_member))
    await env.cog.on_raw_reaction_add(payload(12345, emoji(env.guild, "TOR")))
    bot_member.add_roles.assert_not_awaited()
    env.member.add_roles.assert_not_awaited()
    assert await get_user_team(env.db, 7) is None


async def test_unknown_or_wrong_message_emoji_removed(env):
    await env.cog.on_raw_reaction_add(payload(EAST_ID, "🏒"))
    env.east.remove_reaction.assert_awaited_once_with("🏒", env.member)
    edm = emoji(env.guild, "EDM")  # western team on the eastern message
    await env.cog.on_raw_reaction_add(payload(EAST_ID, edm))
    env.east.remove_reaction.assert_awaited_with(edm, env.member)
    env.member.add_roles.assert_not_awaited()


async def test_pick_needs_finished_onboarding(env):
    newcomer = fake_member(8)
    env.guild.get_member = lambda uid: newcomer if uid == 8 else None
    tor = emoji(env.guild, "TOR")
    await env.cog.on_raw_reaction_add(payload(EAST_ID, tor, user_id=8))
    newcomer.add_roles.assert_not_awaited()
    env.east.remove_reaction.assert_awaited_with(tor, newcomer)
    assert await get_user_team(env.db, 8) is None


async def test_exiled_member_gets_no_team(env):
    """vezina-5p9: an exiled member regains no access, onboarded or not."""
    from vezina.exile import store as exile_store

    await exile_store.add(env.db, 7, "", None)
    tor = emoji(env.guild, "TOR")
    await env.cog.on_raw_reaction_add(payload(EAST_ID, tor))
    env.member.add_roles.assert_not_awaited()
    env.east.remove_reaction.assert_awaited_with(tor, env.member)
    assert await get_user_team(env.db, 7) is None


async def test_team_role_with_permissions_is_not_self_assigned(env):
    """A hand-made team role keeps its permissions until /setup strips them:
    picking it would hand them to any member."""
    leafs = next(r for r in env.guild.roles if r.name == "Toronto Maple Leafs")
    leafs.permissions = discord.Permissions(manage_messages=True, attach_files=True)
    env.cog.bot.get_cog = lambda name: None
    tor = emoji(env.guild, "TOR")
    await env.cog.on_raw_reaction_add(payload(EAST_ID, tor))
    env.member.add_roles.assert_not_awaited()
    env.member.edit.assert_not_awaited()
    env.east.remove_reaction.assert_awaited_with(tor, env.member)
    assert await get_user_team(env.db, 7) is None
    leafs.permissions = discord.Permissions(attach_files=True)  # harmless, but still refused
    await env.cog.on_raw_reaction_add(payload(EAST_ID, tor))
    env.member.add_roles.assert_not_awaited()
    leafs.permissions = discord.Permissions.none()
    await env.cog.on_raw_reaction_add(payload(EAST_ID, tor))
    env.member.add_roles.assert_awaited_once()


def test_privileged_team_role_warning_names_dangerous_flags(caplog):
    r = permissionless(role("Toronto Maple Leafs"))
    r.permissions = discord.Permissions(manage_messages=True, ban_members=True)
    journal = SimpleNamespace(write=MagicMock())
    bot: Any = SimpleNamespace(journal=journal, get_cog=lambda name: None)
    roles_cog.Roles(bot).refuse_privileged(member(7), r)
    assert "ban_members, manage_messages" in caplog.text
    kind = journal.write.call_args.args[0]
    assert kind == "team_role_refused"
    assert journal.write.call_args.kwargs["flags"] == ["ban_members", "manage_messages"]


async def test_reactions_from_one_member_are_handled_one_at_a_time():
    import asyncio
    from types import SimpleNamespace

    from vezina.cogs import roles as roles_mod

    cog = roles_mod.Roles(cast(Any, SimpleNamespace()))
    running, peak = 0, 0

    async def slow(payload, added):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    cog._handle_reaction = slow
    payload = SimpleNamespace(user_id=1)
    await asyncio.gather(cog.handle_reaction(payload, True), cog.handle_reaction(payload, True))
    assert peak == 1


def test_team_picks_rate_limited(monkeypatch):
    from types import SimpleNamespace

    from vezina.cogs import roles as roles_mod

    cog = roles_mod.Roles(cast(Any, SimpleNamespace()))
    clock = [0.0]
    monkeypatch.setattr(pick_limit.time, "monotonic", lambda: clock[0])
    assert [cog.too_fast(1) for _ in range(6)] == [False] * 5 + [True]
    assert not cog.too_fast(2)  # per member
    clock[0] += roles_mod.PICK_WINDOW
    assert not cog.too_fast(1)


async def test_reaction_locks_are_dropped_when_idle():
    import asyncio

    cog = roles_cog.Roles(cast(Any, SimpleNamespace()))
    seen = []

    async def slow(payload, added):
        seen.append(payload.user_id in cog.locks)
        await asyncio.sleep(0.01)

    cog._handle_reaction = slow
    one, two = SimpleNamespace(user_id=1), SimpleNamespace(user_id=2)
    await asyncio.gather(*(cog.handle_reaction(p, True) for p in (one, one, two)))
    assert seen == [True, True, True]
    assert len(cog.locks) == 0

    async def boom(payload, added):
        raise RuntimeError

    cog._handle_reaction = boom
    with pytest.raises(RuntimeError):
        await cog.handle_reaction(one, True)
    assert len(cog.locks) == 0


def test_stale_team_picks_are_forgotten(monkeypatch):
    cog = roles_cog.Roles(cast(Any, SimpleNamespace()))
    clock = [1000.0]
    monkeypatch.setattr(pick_limit.time, "monotonic", lambda: clock[0])
    for uid in range(100):
        cog.too_fast(uid)
    assert len(cog.picks.recent) == 100
    clock[0] += roles_cog.PICK_WINDOW
    cog.too_fast(500)
    assert set(cog.picks.recent) == {500}


def foreign(guild, abbrev):
    """The same-named logo emoji from another server (usable with Nitro)."""
    return FakeEmoji(team(abbrev).emoji_name, id=10_000 + emoji(guild, abbrev).id)


async def test_same_named_emoji_from_another_server_is_not_a_pick(env):
    fake_tor = foreign(env.guild, "TOR")
    await env.cog.on_raw_reaction_add(payload(EAST_ID, fake_tor))
    env.east.remove_reaction.assert_awaited_once_with(fake_tor, env.member)
    env.member.add_roles.assert_not_awaited()
    assert await get_user_team(env.db, 7) is None


async def test_removing_a_foreign_emoji_keeps_the_team(env):
    await set_user_team(env.db, 7, "TOR")
    env.member.roles = [role("Toronto Maple Leafs")]
    await env.cog.on_raw_reaction_remove(payload(EAST_ID, foreign(env.guild, "TOR")))
    env.member.remove_roles.assert_not_awaited()
    env.member.edit.assert_not_awaited()
    assert await get_user_team(env.db, 7) == "TOR"


async def test_ensure_clears_same_named_reactions_of_other_emojis(db):
    channel = selector_channel()
    guild = fake_guild(channel)
    bot = SimpleNamespace(db=db)
    await roles_cog.ensure_selector_messages(bot, guild)
    east = channel.messages[int((await db.kv_get("team_select:east")).split(":")[1])]
    stale = foreign(guild, "TOR")  # e.g. the logo before it was re-uploaded
    real_tor = emoji(guild, "TOR")
    east.reactions = [r for r in east.reactions if r.emoji != real_tor]
    east.reactions += [SimpleNamespace(emoji=stale), SimpleNamespace(emoji="🏒")]
    east.add_reaction.reset_mock()
    await roles_cog.ensure_selector_messages(bot, guild)
    east.clear_reaction.assert_awaited_once_with(stale)
    east.add_reaction.assert_awaited_once_with(real_tor)


# --- vezina-9nf.35: picks on a stale member snapshot ---------------------------


async def test_quick_picks_on_a_stale_snapshot_leave_one_team_role(env):
    """Two picks whose reaction events both predate the first change carry the
    same member snapshot (Toronto): the second still swaps Edmonton for
    Montréal, as the profile says, instead of keeping both team roles."""
    await set_user_team(env.db, 7, "TOR")
    env.member.roles = [role("Toronto Maple Leafs")]
    stale_cache(env.member)  # the gateway's member updates never arrive here
    await env.cog.on_raw_reaction_add(payload(WEST_ID, emoji(env.guild, "EDM"), member=env.member))
    await env.cog.on_raw_reaction_add(payload(EAST_ID, emoji(env.guild, "MTL"), member=env.member))
    assert env.member.discord_roles == [role("Montréal Canadiens")]
    assert await get_user_team(env.db, 7) == "MTL"


async def test_unreacting_right_after_a_pick_takes_the_role_off(env):
    """The cache doesn't show the role just added yet: the unreact still takes
    it off, so the roles agree with the cleared profile."""
    stale_cache(env.member)
    tor = emoji(env.guild, "TOR")
    await env.cog.on_raw_reaction_add(payload(EAST_ID, tor))
    await env.cog.on_raw_reaction_remove(payload(EAST_ID, tor))
    assert env.member.discord_roles == []
    assert await get_user_team(env.db, 7) is None
