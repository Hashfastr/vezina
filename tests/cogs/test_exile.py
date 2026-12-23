from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_guild, fake_interaction, fake_member, fake_role, invoke
from vezina.cogs import exile as cog_mod
from vezina.cogs import onboarding
from vezina.config import Config
from vezina.exile import store
from vezina.onboarding import store as onboarding_store


def role(name, rid, managed=False):
    r = fake_role(name, rid)
    r.managed = managed
    return r


@pytest.fixture
async def env(db):
    exiled, team, booster = role("Exiled", 1), role("Boston Bruins", 2), role("Booster", 3, True)
    unverified, mod = role("Unverified", 4), role("Moderator", 5)
    guild = fake_guild(roles=[exiled, team, booster, unverified, mod])
    alice = fake_member(10, guild=guild, roles=[team, booster])
    staff = fake_member(11, guild=guild, roles=[mod])
    for m in (alice, staff):
        m.voice = None
    guild.members = [alice, staff]
    bot: Any = SimpleNamespace(
        db=db, config=Config(), guilds=[guild], get_guild=lambda _: guild, get_cog=lambda _: None
    )
    return SimpleNamespace(
        cog=cog_mod.Exile(bot),
        bot=bot,
        guild=guild,
        alice=alice,
        staff=staff,
        exiled=exiled,
        booster=booster,
        unverified=unverified,
    )


def inter(env, user=None):
    return fake_interaction(user=user or env.staff, guild=env.guild)


def user_of(member):
    return SimpleNamespace(id=member.id, bot=False, mention=member.mention)


async def test_exile_member_keeps_only_exiled_and_managed_roles(env):
    assert await cog_mod.exile_member(env.bot, env.alice)
    assert set(env.alice.roles) == {env.exiled, env.booster}
    assert not await cog_mod.exile_member(env.bot, env.alice)  # already


async def test_exile_drops_voice(env):
    env.alice.voice = SimpleNamespace(channel=object())
    env.alice.move_to = AsyncMock()
    await cog_mod.exile_member(env.bot, env.alice)
    env.alice.move_to.assert_awaited_once()


def forbid_voice(member):
    member.voice = SimpleNamespace(channel=object())
    member.move_to = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "no move"))


async def test_voice_forbidden_still_exiles_and_counts(env):
    """Without Move Members the role change still stands and is counted."""
    forbid_voice(env.alice)
    await store.add(env.bot.db, env.alice.id, "", 11)
    assert await cog_mod.enforce(env.bot, env.guild) == 1
    assert set(env.alice.roles) == {env.exiled, env.booster}


async def test_add_reports_voice_failure_not_roles(env):
    forbid_voice(env.alice)
    i = inter(env)
    await invoke(env.cog.add, env.cog, i, user_of(env.alice), "")
    text = i.sent[-1][0]
    assert "roles couldn't be changed" not in text
    assert "voice" in text and "Move Members" in text
    assert env.exiled in env.alice.roles


async def test_join_of_listed_member_is_exiled_and_skips_onboarding(env):
    await store.add(env.bot.db, env.alice.id, "troll", 11)
    await env.cog.on_member_join(env.alice)
    await onboarding.admit(env.bot, env.alice)  # runs alongside: must not add Unverified
    assert set(env.alice.roles) == {env.exiled, env.booster}
    assert await onboarding_store.get_profile(env.bot.db, env.alice.id) is None


async def test_onboarding_gate_skips_exiled(env):
    await store.add(env.bot.db, env.alice.id, "", 11)
    await cog_mod.exile_member(env.bot, env.alice)
    assert await onboarding.gate_unonboarded(env.bot, env.guild) == 0
    assert env.unverified not in env.alice.roles


async def test_enforce_step(env):
    await store.add(env.bot.db, env.alice.id, "", 11)
    assert await cog_mod.enforce_step(env.bot, env.guild) == "Members exiled: 1"
    assert await cog_mod.enforce_step(env.bot, env.guild) is None


async def test_add_and_remove_commands(env):
    i = inter(env)
    await invoke(env.cog.add, env.cog, i, user_of(env.alice), "spam")
    assert "Exiled" in i.sent[-1][0]
    assert await store.is_exiled(env.bot.db, env.alice.id)
    assert env.exiled in env.alice.roles

    i = inter(env)
    await invoke(env.cog.remove, env.cog, i, user_of(env.alice))
    assert "back in" in i.sent[-1][0]
    assert not await store.is_exiled(env.bot.db, env.alice.id)
    assert env.exiled not in env.alice.roles
    assert env.unverified in env.alice.roles  # never onboarded: sent to onboarding


async def test_add_refuses_moderators_and_handles_absent_users(env):
    i = inter(env)
    await invoke(env.cog.add, env.cog, i, user_of(env.staff), "")
    assert "Moderators can't" in i.sent[-1][0]
    ghost = SimpleNamespace(id=500, bot=False, mention="<@500>")
    i = inter(env)
    await invoke(env.cog.add, env.cog, i, ghost, "")
    assert "exiled when they join" in i.sent[-1][0]
    i = inter(env)
    await invoke(env.cog.list_exiled, env.cog, i)
    assert "<@500>" in i.sent[-1][0]


async def test_remove_unknown(env):
    i = inter(env)
    await invoke(env.cog.remove, env.cog, i, user_of(env.alice))
    assert "isn't exiled" in i.sent[-1][0]


async def test_store_add_is_idempotent(db):
    assert await store.add(db, 1, "a", None)
    assert not await store.add(db, 1, "b", None)
    assert await store.all_exiled(db) == [(1, "b", (await store.all_exiled(db))[0][2])]


async def test_config_list_exiles_and_unlisting_lets_back_in(env, monkeypatch):
    from vezina.config import ExileConfig

    admitted = AsyncMock()
    monkeypatch.setattr(cog_mod, "admit", admitted)
    await store.add(env.bot.db, 99, "by hand", 11)  # /exile add: config sync leaves it
    env.bot.config = Config(exile=ExileConfig(user_ids=(10, 12)))
    assert await cog_mod.sync_config(env.bot, env.guild) == (2, 0)
    assert await store.exiled_ids(env.bot.db) == {10, 12, 99}
    assert "Members exiled: 1" in (await cog_mod.enforce_step(env.bot, env.guild) or "")
    assert set(env.alice.roles) == {env.exiled, env.booster}

    env.bot.config = Config(exile=ExileConfig(user_ids=(12,)))
    assert await cog_mod.sync_config(env.bot, env.guild) == (0, 1)
    assert await store.exiled_ids(env.bot.db) == {12, 99}
    assert env.exiled not in env.alice.roles
    admitted.assert_awaited_once_with(env.bot, env.alice)


async def test_exile_outlives_a_leave_and_a_privacy_purge(env):
    """vezina-5p9: they must never return. Leaving and rejoining (even after the
    profile retention ran out) lands them in #exile again, not onboarding."""
    from datetime import UTC, datetime, timedelta

    from vezina import privacy

    await onboarding_store.complete_onboarding(env.bot.db, env.alice.id)
    await store.add(env.bot.db, env.alice.id, "troll", 11)
    await privacy.mark_left(env.bot.db, env.alice.id)
    assert await privacy.purge_departed(env.bot.db, datetime.now(UTC) + timedelta(days=1)) == 1
    assert await store.is_exiled(env.bot.db, env.alice.id)
    env.alice.roles[:] = []  # Discord dropped every role
    await env.cog.on_member_join(env.alice)
    await onboarding.admit(env.bot, env.alice, (0.0,))
    assert set(env.alice.roles) == {env.exiled}


async def test_enforce_loop_re_exiles_members(env):
    await store.add(env.bot.db, env.alice.id, "", 11)
    await env.cog.enforce_loop.coro(env.cog)
    assert set(env.alice.roles) == {env.exiled, env.booster}
    assert cog_mod.Exile.enforce_loop.minutes == cog_mod.ENFORCE_MINUTES


async def test_exiling_a_team_mod_revokes_them(env):
    """Exile is absolute: a team moderator's standing goes with /exile add, the
    join and enforce paths alike (cogs.teammods.revoke_exiled)."""
    from vezina.teammods import store as teammods_store

    await teammods_store.add_team_mod(env.bot.db, env.alice.id, "BOS")
    await teammods_store.add_team_mod(env.bot.db, 500, "BOS")  # not in the server
    await invoke(env.cog.add, env.cog, inter(env), user_of(env.alice), "")
    ghost = SimpleNamespace(id=500, bot=False, mention="<@500>")
    await invoke(env.cog.add, env.cog, inter(env), ghost, "")
    assert not await teammods_store.is_any_team_mod(env.bot.db, env.alice.id)
    assert not await teammods_store.is_any_team_mod(env.bot.db, 500)
    await teammods_store.add_team_mod(env.bot.db, env.alice.id, "BOS")  # e.g. a stale row
    assert await cog_mod.enforce(env.bot, env.guild) == 0
    assert not await teammods_store.is_any_team_mod(env.bot.db, env.alice.id)


async def test_enforce_skips_a_member_let_out_meanwhile(env, monkeypatch):
    """The list is read once per pass: an /exile remove during it must not be
    undone, so each member is re-checked before their roles change."""
    roles_before = list(env.alice.roles)

    async def stale(_db):  # read before /exile remove let alice out
        return {env.alice.id}

    monkeypatch.setattr(store, "exiled_ids", stale)
    assert await cog_mod.enforce(env.bot, env.guild) == 0
    assert env.alice.roles == roles_before


async def test_store_keeps_the_in_memory_list_current(db):
    """bot.Vezina's interaction gate reads store.cached_is_exiled: None until
    load_cache, then every add/remove shows at once."""
    await store.add(db, 1, "", None)
    assert store.cached_is_exiled(db, 1) is None
    await store.load_cache(db)
    assert store.cached_is_exiled(db, 1) is True
    await store.add(db, 2, "", None)
    assert store.cached_is_exiled(db, 2) is True
    await store.remove(db, 1)
    assert store.cached_is_exiled(db, 1) is False
    assert await store.exiled_ids(db) == {2}
