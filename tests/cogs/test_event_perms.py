from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_category, fake_channel, fake_guild, fake_member, fake_role
from vezina.cogs import event_perms as cog_mod
from vezina.config import Config, RolesConfig
from vezina.roles.events_lockdown import HELD_BY_BOT

EVENTS = {"create_events": True, "manage_events": True}


class TopRole:
    """The bot's top role: above every role with a lower position."""

    position = 10

    def __gt__(self, role):
        return role.position < self.position


def perm_role(name, rid, *, managed=False, bot=0, position=1, **perms):
    """`bot`: the id of the bot whose integration role this is (0: none)."""
    r = fake_role(name, rid)
    r.permissions = discord.Permissions(**perms)
    r.managed = managed or bool(bot)
    r.position = position
    r.is_default.return_value = False
    r.is_bot_managed.return_value = bool(bot)
    r.tags = SimpleNamespace(bot_id=bot) if bot else None
    r.edit = AsyncMock()
    return r


def forbidden():
    return discord.Forbidden(MagicMock(status=403), "Missing Permissions")


@pytest.fixture
def env():
    fans = perm_role("Fans", 1, send_messages=True, **EVENTS)
    high = perm_role("Event Host", 2, position=11, create_events=True)
    mod = perm_role("Moderator", 3, manage_messages=True, **EVENTS)
    admins = perm_role("Owners", 4, administrator=True, create_events=True)
    managers = perm_role("Managers", 5, manage_guild=True, **EVENTS)
    bot_role = perm_role("Vezina", 6, bot=99, position=10, **EVENTS)
    other_bot_role = perm_role("Sesh", 10, bot=77, **EVENTS)
    plain = perm_role("Plain", 7, send_messages=True)
    booster = perm_role("Server Booster", 8, managed=True, create_events=True)
    bettmens = perm_role("Bettmens", 9, **EVENTS)
    fan = fake_member(20, roles=[fans])
    staff = fake_member(21, roles=[mod])
    me = fake_member(99, bot=True, roles=[bot_role], top=TopRole())
    other_bot = fake_member(77, bot=True, roles=[other_bot_role])
    lounge = fake_category("Lounge")
    lounge.id = 50
    voice = fake_channel("voice-chat", lounge, discord.VoiceChannel, channel_id=51)
    guild = fake_guild(
        roles=[
            fans,
            high,
            mod,
            admins,
            managers,
            bot_role,
            plain,
            booster,
            bettmens,
            other_bot_role,
        ],
        categories=[lounge],
        channels=[voice],
        members=[fan, staff, me, other_bot],
    )
    everyone = guild.default_role
    everyone.id = 1000
    everyone.permissions = discord.Permissions(view_channel=True, create_events=True)
    everyone.managed = False
    everyone.position = 0
    everyone.is_default.return_value = True
    everyone.is_bot_managed.return_value = False
    everyone.edit = AsyncMock()
    guild.me = me
    bot = SimpleNamespace(config=Config(), journal=MagicMock(), get_cog=lambda name: None)
    return SimpleNamespace(**locals())


async def test_event_perms_taken_from_everyone_and_non_staff_roles(env):
    line = await cog_mod.events_lockdown_step(env.bot, env.guild)

    for role in (env.everyone, env.fans, env.booster, env.other_bot_role):
        perms = role.edit.await_args.kwargs["permissions"]
        assert not perms.create_events and not perms.manage_events
    assert env.everyone.edit.await_args.kwargs["permissions"].view_channel
    assert env.fans.edit.await_args.kwargs["permissions"].send_messages
    for role in (env.mod, env.admins, env.managers, env.bot_role, env.plain, env.high):
        role.edit.assert_not_awaited()
    env.bettmens.edit.assert_not_awaited()  # the configured admin role is staff
    assert line is not None
    first, note = line.split("\n")
    assert first == "Create/Manage Events taken from 4 roles (moderators only)"
    assert note == (
        "⚠️ Remove Create Events from @Event Host yourself (Server Settings → Roles; "
        "it sits above the bot's role): only moderators may add events."
    )
    kinds = [c.args[0] for c in env.bot.journal.write.call_args_list]
    assert kinds == ["events_lockdown"] * 4


async def test_a_booster_role_is_stripped_though_managed(env):
    taken, _ = await cog_mod.strip_roles(env.bot, env.guild, [env.mod])
    assert taken[env.booster.id] == frozenset({"create_events"})
    env.bot_role.edit.assert_not_awaited()


async def test_a_role_edit_refused_by_discord_is_noted_with_its_error(env):
    env.fans.edit.side_effect = forbidden()
    line = await cog_mod.events_lockdown_step(env.bot, env.guild)
    assert line is not None
    assert (
        "⚠️ Remove Create Events, Manage Events from @Fans yourself (Server Settings → "
        "Roles; Discord refused the bot: Missing Permissions)"
    ) in line


async def test_a_role_the_bot_holds_is_left_for_an_admin(env):
    env.me.roles.append(env.fans)
    env.bot_role.permissions = discord.Permissions()  # the bot's events come from @Fans
    line = await cog_mod.events_lockdown_step(env.bot, env.guild)
    env.fans.edit.assert_not_awaited()
    assert line is not None
    assert f"@Fans yourself (Server Settings → Roles; {HELD_BY_BOT})" in line
    assert not line.endswith(cog_mod.BOT_NOTE)  # it keeps them through @Fans


async def test_overwrites_allowing_events_to_non_staff_are_neutralized(env):
    env.lounge.overwrites = {
        env.fans: discord.PermissionOverwrite(create_events=True, send_messages=True),
        env.mod: discord.PermissionOverwrite(create_events=True),
        env.bot_role: discord.PermissionOverwrite(manage_events=True),
        env.me: discord.PermissionOverwrite(manage_events=True),
        env.staff: discord.PermissionOverwrite(manage_events=True),
        env.fan: discord.PermissionOverwrite(manage_events=True, connect=False),
        env.booster: discord.PermissionOverwrite(create_events=True),
        env.bettmens: discord.PermissionOverwrite(create_events=True),
        env.other_bot_role: discord.PermissionOverwrite(create_events=True),
        env.other_bot: discord.PermissionOverwrite(manage_events=True, create_events=False),
    }
    env.voice.overwrites = {env.plain: discord.PermissionOverwrite(speak=True)}

    line = await cog_mod.clear_overwrites(env.bot, env.guild, [env.mod])

    assert line == (5, [])
    sent = env.lounge.edit.await_args.kwargs["overwrites"]
    assert sent[env.fans].create_events is None and sent[env.fans].send_messages is True
    assert sent[env.fan].manage_events is None and sent[env.fan].connect is False
    assert sent[env.booster].create_events is None
    assert sent[env.other_bot_role].create_events is None
    # only the allow goes: the deny of the other flag stays
    assert sent[env.other_bot].manage_events is None
    assert sent[env.other_bot].create_events is False
    for kept in (env.mod, env.bot_role, env.me, env.staff, env.bettmens):
        assert sent[kept] == env.lounge.overwrites[kept]
    env.voice.edit.assert_not_awaited()
    data = env.bot.journal.write.call_args.kwargs
    assert data["channel_id"] == 50 and data["target_ids"] == sorted([1, 8, 10, 20, 77])


async def test_an_overwrite_the_bot_cannot_edit_is_noted(env):
    env.voice.overwrites = {env.everyone: discord.PermissionOverwrite(create_events=True)}
    env.voice.edit.side_effect = discord.Forbidden(MagicMock(status=403), "Missing Access")
    count, notes = await cog_mod.clear_overwrites(env.bot, env.guild, [env.mod])
    assert count == 0 and "#voice-chat (Missing Access)" in notes[0]


async def test_the_bot_needs_the_event_perms_itself(env):
    env.bot_role.permissions = discord.Permissions(create_events=True)
    line = await cog_mod.events_lockdown_step(env.bot, env.guild)
    assert line is not None and line.endswith(cog_mod.BOT_NOTE)
    env.me.guild_permissions = discord.Permissions(administrator=True)
    for role in (env.fans, env.everyone, env.high, env.booster, env.other_bot_role):
        role.permissions = discord.Permissions()
    assert await cog_mod.events_lockdown_step(env.bot, env.guild) is None


async def test_the_bot_losing_its_events_with_everyone_is_noted(env):
    env.bot_role.permissions = discord.Permissions(manage_events=True)
    # @everyone's Create Events was all the bot had: the cache still shows it
    assert cog_mod.bot_keeps_event_perms(env.guild, {})
    taken = {env.everyone.id: frozenset({"create_events"})}
    assert not cog_mod.bot_keeps_event_perms(env.guild, taken)
    line = await cog_mod.events_lockdown_step(env.bot, env.guild)
    assert line is not None and line.endswith(cog_mod.BOT_NOTE)


async def test_every_moderator_role_is_staff(env):
    """A second moderator role (`[roles] moderator_ids`) keeps its event
    permissions and overwrites, like the first."""
    senior = perm_role("Senior Mods", 11, **EVENTS)
    env.guild.roles.append(senior)
    env.guild.get_role = {r.id: r for r in env.guild.roles}.get
    env.bot.config = Config(roles=RolesConfig(moderator_id=3, moderator_ids=(11,)))
    env.lounge.overwrites = {senior: discord.PermissionOverwrite(create_events=True)}

    await cog_mod.events_lockdown_step(env.bot, env.guild)

    senior.edit.assert_not_awaited()
    env.mod.edit.assert_not_awaited()
    env.lounge.edit.assert_not_awaited()  # its overwrite allows them still
    env.fans.edit.assert_awaited_once()


async def test_an_event_by_a_second_moderator_role_holder_is_kept(env, cog):
    senior = perm_role("Senior Mods", 11)
    env.guild.get_role = {r.id: r for r in [*env.guild.roles, senior]}.get
    env.bot.config = Config(roles=RolesConfig(moderator_id=3, moderator_ids=(11,)))
    holder = fake_member(32, roles=[senior])
    env.guild.members.append(holder)
    event = scheduled_event(env, holder.id)
    await cog.on_scheduled_event_create(event)
    event.delete.assert_not_awaited()


def scheduled_event(env, creator_id, name="Watch party"):
    event = MagicMock(spec=discord.ScheduledEvent)
    event.id, event.name, event.creator_id, event.guild = 500, name, creator_id, env.guild
    event.delete = AsyncMock()
    return event


@pytest.fixture
def cog(env):
    env.guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "x"))
    return cog_mod.EventPerms(env.bot)


@pytest.mark.parametrize("who", ["fan", "other_bot"])
async def test_an_event_by_a_non_moderator_is_deleted_and_logged(env, cog, who):
    member = getattr(env, who)
    event = scheduled_event(env, member.id)
    await cog.on_scheduled_event_create(event)
    event.delete.assert_awaited_once_with(reason=cog_mod.EVENT_REASON)
    kind = env.bot.journal.write.call_args.args[0]
    data = env.bot.journal.write.call_args.kwargs
    assert kind == "event_removed" and data["creator_id"] == member.id
    assert data["line"] == (
        f"🗓️ Deleted event “Watch party” by <@{member.id}>: only moderators may add events"
    )


async def test_events_by_the_bot_and_staff_are_kept(env, cog):
    admin = fake_member(30, roles=[env.bettmens])  # the configured admin role, no perms
    manager = fake_member(31, perms=discord.Permissions(manage_guild=True))
    env.guild.members.extend([admin, manager])
    for creator in (env.me, env.staff, admin, manager):
        event = scheduled_event(env, creator.id)
        await cog.on_scheduled_event_create(event)
        event.delete.assert_not_awaited()
    env.bot.journal.write.assert_not_called()


async def test_an_event_by_a_creator_not_cached_is_judged_once_fetched(env, cog):
    env.guild.fetch_member = AsyncMock(return_value=env.staff)
    kept = scheduled_event(env, 555)
    await cog.on_scheduled_event_create(kept)
    kept.delete.assert_not_awaited()
    env.guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "x"))
    gone = scheduled_event(env, 556)  # left the server: not staff
    await cog.on_scheduled_event_create(gone)
    gone.delete.assert_awaited_once()


async def test_an_event_whose_creator_is_unknown_is_left_alone(env, cog, caplog):
    no_creator = scheduled_event(env, None)
    await cog.on_scheduled_event_create(no_creator)
    env.guild.fetch_member = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500), "boom")
    )
    unreachable = scheduled_event(env, 557)
    await cog.on_scheduled_event_create(unreachable)
    no_creator.delete.assert_not_awaited()
    unreachable.delete.assert_not_awaited()
    assert "creator 557 unknown" in caplog.text


async def test_an_event_the_bot_cannot_delete_is_reported(env, cog):
    event = scheduled_event(env, env.fan.id)
    event.delete.side_effect = forbidden()
    await cog.on_scheduled_event_create(event)
    assert env.bot.journal.write.call_args.args[0] == "event_removal_failed"


@pytest.mark.parametrize("fails", [False, True])
async def test_a_link_in_the_event_name_is_not_clickable_in_the_mod_log(env, cog, fails):
    """The member-written name is defanged on one line; the journal keeps it raw."""
    name = "Free nitro https://example.com/x\nclaim now"
    event = scheduled_event(env, env.fan.id, name=name)
    if fails:
        event.delete.side_effect = forbidden()
    await cog.on_scheduled_event_create(event)
    data = env.bot.journal.write.call_args.kwargs
    assert "“Free nitro `https://example[.]com/x` claim now”" in data["line"]
    assert "https://example.com" not in data["line"]
    if not fails:
        assert data["name"] == name


def test_an_uncached_role_overwrite_is_mentioned_as_a_role():
    assert cog_mod.target_mention(discord.Object(5, type=discord.Role)) == "<@&5>"
    assert cog_mod.target_mention(discord.Object(5, type=discord.Member)) == "<@5>"


def test_step_runs_after_the_layout():
    assert (24, cog_mod.events_lockdown_step) in cog_mod.EventPerms.setup_steps
