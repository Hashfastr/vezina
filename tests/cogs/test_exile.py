import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_guild, fake_interaction, fake_member, fake_role, invoke, stale_cache
from vezina.cogs import exile as cog_mod
from vezina.cogs import onboarding
from vezina.config import Config
from vezina.exile import store
from vezina.exile.locks import exile_lock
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


async def test_exile_roles_list_is_built_from_discord_not_the_stale_cache(env):
    """vezina-9nf.71: a managed role (a boost) Discord holds but the cache
    lacks stays in the list sent, and roles already gone aren't sent back."""
    boost2 = role("Twitch Sub", 6, True)
    env.guild.roles.append(boost2)
    stale_cache(env.alice)
    env.alice.discord_roles[:] = [env.booster, boost2]  # team role gone, a new boost
    assert await cog_mod.exile_roles(env.bot, env.alice)
    env.alice.edit.assert_awaited_once()
    assert env.alice.discord_roles == [env.booster, boost2, env.exiled]


async def test_exile_roles_sends_nothing_if_discord_already_has_it_right(env):
    stale_cache(env.alice)
    env.alice.discord_roles[:] = [env.booster, env.exiled]  # the cache still shows the team
    assert not await cog_mod.exile_roles(env.bot, env.alice)
    env.alice.edit.assert_not_awaited()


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
    # Exiled comes off in admit's request (see test_release_takes_exiled_off_in_the_restore)
    admitted.assert_awaited_once_with(env.bot, env.alice, also_remove=[env.exiled])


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


# --- vezina-d9z: deadline, role gains, races ----------------------------------


async def test_add_and_remove_defer_before_the_slow_work(env, monkeypatch):
    """revoke_exiled walks every team category and release gives roles back:
    both can outlast Discord's 3 s deadline, so the command acknowledges first."""
    i = inter(env)

    async def revoke(*_args):
        assert i.response.done, "revoke_exiled before the defer"

    monkeypatch.setattr(cog_mod, "revoke_exiled", revoke)
    await invoke(env.cog.add, env.cog, i, user_of(env.alice), "")
    assert i.response.deferred and "Exiled" in i.sent[-1][0]

    i = inter(env)
    real_release = cog_mod.release

    async def release(*args):
        assert i.response.done, "release before the defer"
        return await real_release(*args)

    monkeypatch.setattr(cog_mod, "release", release)
    await invoke(env.cog.remove, env.cog, i, user_of(env.alice))
    assert i.response.deferred and "back in" in i.sent[-1][0]


def before_of(member):
    return SimpleNamespace(roles=list(member.roles))


async def test_a_role_gained_while_exiled_is_taken_off_again(env, monkeypatch):
    recorded = MagicMock()
    monkeypatch.setattr(cog_mod, "record", recorded)
    await store.add(env.bot.db, env.alice.id, "", 11)
    await cog_mod.exile_member(env.bot, env.alice)
    before = before_of(env.alice)
    env.alice.roles.append(env.unverified)  # e.g. the onboarding gate raced the exile
    await env.cog.on_member_update(before, env.alice)
    assert set(env.alice.roles) == {env.exiled, env.booster}
    assert recorded.call_args.args[1] == "exile_restrip"


async def test_a_role_gained_by_a_member_let_out_meanwhile_stays(env, monkeypatch):
    """Listed when the update came in, let out before the re-strip took the
    exile_lock (cog_mod.while_exiled): the release stands."""
    recorded = MagicMock()
    monkeypatch.setattr(cog_mod, "record", recorded)
    answers = iter([True, False])  # before the lock, then under it

    async def is_exiled(_db, _user_id):
        return next(answers)

    monkeypatch.setattr(store, "is_exiled", is_exiled)
    before = before_of(env.alice)
    env.alice.roles.append(env.unverified)
    await env.cog.on_member_update(before, env.alice)
    assert env.unverified in env.alice.roles
    env.alice.edit.assert_not_awaited()
    recorded.assert_not_called()


async def test_role_gains_of_members_not_exiled_are_left_alone(env):
    before = before_of(env.alice)
    env.alice.roles.append(env.unverified)
    await env.cog.on_member_update(before, env.alice)
    assert env.unverified in env.alice.roles
    env.alice.edit.assert_not_awaited()


async def test_gaining_the_exiled_role_itself_changes_nothing(env):
    """The bot's own exile edit comes back as a member update: no second edit."""
    await store.add(env.bot.db, env.alice.id, "", 11)
    before = before_of(env.alice)
    env.alice.roles[:] = [env.exiled, env.booster]
    await env.cog.on_member_update(before, env.alice)
    env.alice.edit.assert_not_awaited()


async def test_a_release_during_enforce_stands(env, monkeypatch):
    """enforce read "exiled" and is mid-way through exiling when /exile remove
    lets the member out: the release runs after the exile, not before it, so
    the member ends up out (enforce/release race)."""
    import asyncio

    gate = asyncio.Event()
    started = asyncio.Event()

    async def slow_revoke(*_args):
        started.set()
        await gate.wait()

    monkeypatch.setattr(cog_mod, "revoke_exiled", slow_revoke)
    await store.add(env.bot.db, env.alice.id, "", 11)
    enforcing = asyncio.create_task(cog_mod.enforce(env.bot, env.guild))
    await started.wait()
    i = inter(env)
    removing = asyncio.create_task(invoke(env.cog.remove, env.cog, i, user_of(env.alice)))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(enforcing, removing)
    assert "back in" in i.sent[-1][0]
    assert not await store.is_exiled(env.bot.db, env.alice.id)
    assert env.exiled not in env.alice.roles


async def test_onboarding_gate_rechecks_exile_under_the_lock(env, monkeypatch):
    """The gate reads the exiled list once per pass: a member exiled since must
    not get Unverified (it would show them #welcome)."""
    from vezina.exile import store as exile_store

    await store.add(env.bot.db, env.alice.id, "", 11)
    await cog_mod.exile_member(env.bot, env.alice)

    async def stale(_db):  # read before /exile add
        return set()

    monkeypatch.setattr(exile_store, "exiled_ids", stale)
    assert await onboarding.gate_unonboarded(env.bot, env.guild) == 0
    assert env.unverified not in env.alice.roles


# --- vezina-3nb: a kept managed role that allows a view -----------------------


def booster_lounge(env):
    """#lounge allows the (member-held) booster role View Channel."""
    env.booster.is_bot_managed = MagicMock(return_value=False)
    env.booster.permissions = discord.Permissions.none()
    lounge = MagicMock()
    lounge.name = "lounge"
    lounge.overwrites_for = lambda r: discord.PermissionOverwrite(view_channel=r is env.booster)
    env.guild.channels = [lounge]
    return lounge


async def test_setup_reports_exiled_members_a_managed_role_still_shows_channels(env):
    booster_lounge(env)
    await store.add(env.bot.db, env.alice.id, "", 11)
    line = await cog_mod.enforce_step(env.bot, env.guild) or ""
    assert "Members exiled: 1" in line
    assert "<@10>: @Booster (#lounge)" in line
    assert set(env.alice.roles) == {env.exiled, env.booster}  # still can't be taken


async def test_add_notes_a_managed_role_that_still_shows_channels(env):
    booster_lounge(env)
    i = inter(env)
    await invoke(env.cog.add, env.cog, i, user_of(env.alice), "")
    assert "can't take off: @Booster (#lounge)" in i.sent[-1][0]


async def test_gaining_a_managed_role_while_exiled_is_reported(env, monkeypatch):
    """A boost while exiled: the role can't be taken, so #mod-log hears of it."""
    booster_lounge(env)
    recorded = MagicMock()
    monkeypatch.setattr(cog_mod, "record", recorded)
    await store.add(env.bot.db, env.alice.id, "", 11)
    env.alice.roles[:] = [env.exiled]
    before = before_of(env.alice)
    env.alice.roles.append(env.booster)
    await env.cog.on_member_update(before, env.alice)
    assert env.booster in env.alice.roles
    env.alice.edit.assert_not_awaited()
    assert recorded.call_args.args[1] == "exile_escape"
    assert "#lounge" in recorded.call_args.args[2]


# --- vezina-9nf.19: letting out on a stale member cache -----------------------


async def onboarded_and_exiled(env):
    """alice finished onboarding (Male, Boston) and is exiled: only Exiled and
    the booster role left. Returns the Male and Boston roles."""
    from vezina.roles.selector import set_user_team

    male = role("Male", 6)
    env.guild.roles.append(male)
    bos = next(r for r in env.guild.roles if r.name == "Boston Bruins")
    bos.permissions = discord.Permissions.none()  # as /setup leaves team roles
    db, uid = env.bot.db, env.alice.id
    await onboarding_store.set_gender(db, uid, "male")
    await onboarding_store.assume_defaults(db, uid)
    await set_user_team(db, uid, "BOS")
    await onboarding_store.complete_onboarding(db, uid)
    await store.add(db, uid, "", 11)
    await cog_mod.exile_member(env.bot, env.alice)
    assert set(env.alice.roles) == {env.exiled, env.booster}
    return male, bos


async def test_release_takes_exiled_off_in_the_restore(env):
    """discord.py updates member.roles only with the gateway's member update: a
    separate remove_roles, then the restore's full role list built from the
    cache, put Exiled straight back. The restore's one request takes it off."""
    male, bos = await onboarded_and_exiled(env)
    stale_cache(env.alice)
    i = inter(env)
    await invoke(env.cog.remove, env.cog, i, user_of(env.alice))
    assert i.sent[-1][0] == f"{env.alice.mention} is back in."
    assert set(env.alice.discord_roles) == {env.booster, male, bos}
    env.alice.remove_roles.assert_not_awaited()


async def test_release_whose_restore_fails_still_lets_them_out(env):
    """If their roles can't be given back, Exiled still comes off on its own
    (/setup and the gate sweep catch up on the rest), and the moderator hears."""
    await store.add(env.bot.db, env.alice.id, "", 11)
    await cog_mod.exile_member(env.bot, env.alice)
    env.alice.edit = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "down"))
    i = inter(env)
    await invoke(env.cog.remove, env.cog, i, user_of(env.alice))
    assert "couldn't be given back yet; /setup retries" in i.sent[-1][0]
    assert set(env.alice.roles) == {env.booster}


async def cut_short_release(env):
    """vezina-9nf.72: /exile remove took alice off the list, then the bot
    stopped before release: she holds Exiled, unlisted."""
    male, bos = await onboarded_and_exiled(env)
    await store.remove(env.bot.db, env.alice.id)
    return male, bos


async def test_startup_lets_out_a_member_holding_exiled_unlisted(env, monkeypatch):
    male, bos = await cut_short_release(env)
    recorded = MagicMock()
    monkeypatch.setattr(cog_mod, "record", recorded)
    await env.cog.on_ready()
    assert set(env.alice.roles) == {env.booster, male, bos}
    assert recorded.call_args.args[1] == "unexile_repair"
    assert env.alice.mention in recorded.call_args.args[2]
    await env.cog.on_ready()
    assert recorded.call_count == 1  # nothing left to repair


async def test_setup_step_lets_out_a_member_holding_exiled_unlisted(env):
    male, bos = await cut_short_release(env)
    line = await cog_mod.enforce_step(env.bot, env.guild)
    assert line == "let out (held Exiled, not listed): 1"
    assert set(env.alice.roles) == {env.booster, male, bos}


async def test_release_unlisted_leaves_listed_members_exiled(env):
    await store.add(env.bot.db, env.alice.id, "", 11)
    await cog_mod.exile_member(env.bot, env.alice)
    assert await cog_mod.release_unlisted(env.bot, env.guild) == 0
    assert set(env.alice.roles) == {env.exiled, env.booster}


async def test_a_reconnect_leaves_a_hand_given_exiled_role_alone(env):
    """on_ready also follows gateway reconnects: the repair runs at the first
    only, so an Exiled role a moderator gave by hand isn't taken off at a
    random reconnect. /setup still lets them out."""
    await env.cog.on_ready()  # startup: nothing to repair
    env.alice.roles.append(env.exiled)  # by hand, not /exile add
    await env.cog.on_ready()  # a reconnect
    assert env.exiled in env.alice.roles
    env.alice.edit.assert_not_awaited()
    env.alice.remove_roles.assert_not_awaited()
    assert await cog_mod.enforce_step(env.bot, env.guild) == "let out (held Exiled, not listed): 1"
    assert env.exiled not in env.alice.roles


async def release_unlisted_while_locked(env, monkeypatch, meanwhile):
    """release_unlisted with alice snapshotted as holding Exiled, unlisted, and
    `meanwhile` run before it gets her exile_lock. Returns record's mock."""
    await cut_short_release(env)
    recorded = MagicMock()
    monkeypatch.setattr(cog_mod, "record", recorded)
    async with exile_lock(env.alice.id):
        task = asyncio.create_task(cog_mod.release_unlisted(env.bot, env.guild))
        for _ in range(10):  # until it waits for the lock
            await asyncio.sleep(0)
        assert not task.done()
        await meanwhile()
    assert await task == 0
    return recorded


async def test_release_unlisted_skips_a_member_who_left_meanwhile(env, monkeypatch):
    async def leave():
        env.guild.members.remove(env.alice)

    recorded = await release_unlisted_while_locked(env, monkeypatch, leave)
    recorded.assert_not_called()  # no "let out" line for nobody


async def test_release_unlisted_skips_a_member_let_out_meanwhile(env, monkeypatch):
    """A concurrent /exile remove released her first: no second release, and
    no unexile_repair line next to the moderator's unexile."""

    async def let_out():
        await cog_mod.release(env.bot, env.guild, env.alice.id)
        env.alice.edit.reset_mock()

    recorded = await release_unlisted_while_locked(env, monkeypatch, let_out)
    recorded.assert_not_called()
    env.alice.edit.assert_not_awaited()


async def test_release_unlisted_skips_a_member_exiled_meanwhile(env, monkeypatch):
    async def exile_again():
        await store.add(env.bot.db, env.alice.id, "", 11)

    recorded = await release_unlisted_while_locked(env, monkeypatch, exile_again)
    recorded.assert_not_called()
    assert env.exiled in env.alice.roles


async def test_remove_lets_out_a_member_holding_exiled_unlisted(env):
    """/exile remove no longer answers "isn't exiled" to a cut-short release."""
    male, bos = await cut_short_release(env)
    i = inter(env)
    await invoke(env.cog.remove, env.cog, i, user_of(env.alice))
    assert i.sent[-1][0] == f"{env.alice.mention} is back in."
    assert set(env.alice.roles) == {env.booster, male, bos}
    i = inter(env)
    await invoke(env.cog.remove, env.cog, i, user_of(env.alice))
    assert i.sent[-1][0] == f"{env.alice.mention} isn't exiled."


# --- vezina-9nf.41: a member's own View Channel allow -------------------------


def own_overwrite_channels(env):
    """#den allows alice View Channel (and Send Messages) in her own overwrite;
    #exile does too, and keeps it."""
    from tests.fakes import FakeTarget
    from vezina import names

    den, exile = FakeTarget("den"), FakeTarget(names.EXILE)
    allow = discord.PermissionOverwrite(view_channel=True, send_messages=True)
    den.overwrites[env.alice.id] = allow
    exile.overwrites[env.alice.id] = discord.PermissionOverwrite(view_channel=True)
    env.guild.channels = [den, exile]
    return den, exile


async def test_exiling_takes_a_members_own_view_allow_out(env, monkeypatch):
    """A member overwrite applies after every role's: its View Channel allow
    beats the Exiled deny. Exiling takes it out (the rest of the overwrite
    stays) and #mod-log says where, so it can be put back after a release."""
    recorded = MagicMock()
    monkeypatch.setattr(cog_mod, "record", recorded)
    den, exile = own_overwrite_channels(env)
    await store.add(env.bot.db, env.alice.id, "", 11)
    assert await cog_mod.enforce(env.bot, env.guild) == 1
    assert den.overwrites[env.alice.id] == discord.PermissionOverwrite(send_messages=True)
    assert exile.overwrites[env.alice.id].view_channel is True
    assert recorded.call_args.args[1] == "exile_overwrites"
    assert "#den" in recorded.call_args.args[2]
    assert await cog_mod.escapes_report(env.bot, env.guild) is None


async def test_add_reports_an_own_view_allow_it_could_not_take_out(env):
    den, _ = own_overwrite_channels(env)
    den.set_permissions = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "no"))
    i = inter(env)
    await invoke(env.cog.add, env.cog, i, user_of(env.alice), "")
    assert "through their own overwrite (#den)" in i.sent[-1][0]
    line = await cog_mod.enforce_step(env.bot, env.guild) or ""
    assert "<@10>: their own overwrite (#den)" in line


async def test_add_says_which_own_view_allows_it_took_out(env):
    own_overwrite_channels(env)
    i = inter(env)
    await invoke(env.cog.add, env.cog, i, user_of(env.alice), "")
    text = i.sent[-1][0]
    assert "Took their own View Channel allow out in #den." in text
    assert "⚠️" not in text
