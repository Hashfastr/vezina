from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from vezina.cogs import roles as roles_cog
from vezina.nhl.teams import TEAMS, team
from vezina.onboarding import store as profiles
from vezina.roles.selector import get_user_team, set_user_team

CHANNEL_ID = 500
EAST_ID, WEST_ID = 1001, 1002


@dataclass(frozen=True)
class FakeEmoji:
    name: str
    id: int = 1

    def __str__(self) -> str:
        return f"<:{self.name}:{self.id}>"


@dataclass(frozen=True)
class FakeRole:
    name: str


@dataclass
class FakeMessage:
    id: int
    embeds: list = field(default_factory=list)
    reactions: list = field(default_factory=list)

    def __post_init__(self):
        self.add_reaction = AsyncMock(
            side_effect=lambda e: self.reactions.append(SimpleNamespace(emoji=e))
        )
        self.edit = AsyncMock()
        self.remove_reaction = AsyncMock()


class FakeChannel:
    def __init__(self, messages=()):
        self.id = CHANNEL_ID
        self.name = "team-select"
        self.messages = {m.id: m for m in messages}
        self.next_id = 2000

    async def send(self, embed):
        msg = FakeMessage(self.next_id, embeds=[embed])
        self.next_id += 1
        self.messages[msg.id] = msg
        return msg

    async def fetch_message(self, message_id):
        if message_id not in self.messages:
            raise discord.NotFound(MagicMock(status=404), "gone")
        return self.messages[message_id]

    def get_partial_message(self, message_id):
        return self.messages.setdefault(message_id, FakeMessage(message_id))


def fake_guild(channel=None, members=()):
    emojis = [FakeEmoji(t.emoji_name, i) for i, t in enumerate(TEAMS)]
    channels = [channel] if channel else []
    return SimpleNamespace(
        id=1,
        emojis=emojis,
        roles=[FakeRole(t.name) for t in TEAMS],
        text_channels=channels,
        get_channel=lambda cid: next((c for c in channels if c.id == cid), None),
        get_member=lambda uid: next((m for m in members if m.id == uid), None),
    )


def fake_member(uid=7, bot=False, roles=()):
    member = SimpleNamespace(
        id=uid,
        bot=bot,
        roles=list(roles),
        guild=SimpleNamespace(default_role=FakeRole("@everyone")),
        add_roles=AsyncMock(),
        remove_roles=AsyncMock(),
        edit=AsyncMock(),
    )
    return member


def emoji(guild, abbrev):
    return next(e for e in guild.emojis if e.name == team(abbrev).emoji_name)


def test_registered_as_setup_step_after_emojis():
    assert (10, roles_cog.ensure_selector_messages) in roles_cog.Roles.setup_steps


async def test_ensure_posts_and_persists(db):
    channel = FakeChannel()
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
    channel = FakeChannel()
    guild = fake_guild(channel)
    bot = SimpleNamespace(db=db)
    await roles_cog.ensure_selector_messages(bot, guild)
    old_west = await db.kv_get("team_select:west")
    del channel.messages[int(old_west.split(":")[1])]
    assert await roles_cog.ensure_selector_messages(bot, guild) == (
        "Team selector messages posted: 1"
    )
    assert await db.kv_get("team_select:west") != old_west


async def test_ensure_without_channel(db):
    result = await roles_cog.ensure_selector_messages(SimpleNamespace(db=db), fake_guild())
    assert result is not None and "not found" in result


@pytest.fixture
async def env(db):
    east, west = FakeMessage(EAST_ID), FakeMessage(WEST_ID)
    channel = FakeChannel([east, west])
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
        FakeRole("Toronto Maple Leafs"), reason=roles_cog.REASON
    )
    env.member.remove_roles.assert_not_awaited()
    assert await get_user_team(env.db, 7) == "TOR"


async def test_switch_removes_old_role_and_reaction(env):
    await set_user_team(env.db, 7, "TOR")
    env.member.roles = [FakeRole("@everyone"), FakeRole("Fan"), FakeRole("Toronto Maple Leafs")]
    await env.cog.on_raw_reaction_add(payload(WEST_ID, emoji(env.guild, "EDM")))
    # one request for the swap, @everyone left out
    env.member.edit.assert_awaited_once_with(
        roles=[FakeRole("Fan"), FakeRole("Edmonton Oilers")], reason=roles_cog.REASON
    )
    env.member.remove_roles.assert_not_awaited()
    env.member.add_roles.assert_not_awaited()
    env.east.remove_reaction.assert_awaited_once_with(emoji(env.guild, "TOR"), env.member)
    assert await get_user_team(env.db, 7) == "EDM"


async def test_unreact_current_clears_team(env):
    await set_user_team(env.db, 7, "TOR")
    env.member.roles = [FakeRole("Toronto Maple Leafs")]
    await env.cog.on_raw_reaction_remove(payload(EAST_ID, emoji(env.guild, "TOR")))
    env.member.remove_roles.assert_awaited_once_with(
        FakeRole("Toronto Maple Leafs"), reason=roles_cog.REASON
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
    monkeypatch.setattr(roles_mod.time, "monotonic", lambda: clock[0])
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
    assert cog.locks == {} and cog.lock_users == {}

    async def boom(payload, added):
        raise RuntimeError

    cog._handle_reaction = boom
    with pytest.raises(RuntimeError):
        await cog.handle_reaction(one, True)
    assert cog.locks == {} and cog.lock_users == {}


def test_stale_team_picks_are_forgotten(monkeypatch):
    cog = roles_cog.Roles(cast(Any, SimpleNamespace()))
    clock = [1000.0]
    monkeypatch.setattr(roles_cog.time, "monotonic", lambda: clock[0])
    for uid in range(100):
        cog.too_fast(uid)
    assert len(cog.picks) == 100
    clock[0] += roles_cog.PICK_WINDOW
    cog.too_fast(500)
    assert set(cog.picks) == {500}
