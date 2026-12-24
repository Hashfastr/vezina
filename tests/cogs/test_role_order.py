from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord

from tests.fakes import fake_interaction
from vezina.cogs import role_order as cog_mod
from vezina.cogs.setup import collect_steps
from vezina.config import Config, RolesConfig


class Role:
    def __init__(self, rid, name, color=0, perms=None, managed=False):
        self.id, self.name, self.managed = rid, name, managed
        self.colour = SimpleNamespace(value=color)
        self.permissions = perms or discord.Permissions.none()
        self.edit = AsyncMock(side_effect=self._edit)

    async def _edit(self, permissions=None, reason=None):
        self.permissions = permissions

    def is_default(self):
        return self.name == "@everyone"

    def __repr__(self):
        return f"@{self.name}"


def make_guild(bruins_perms=None):
    """Bottom to top, as discord.Guild.roles."""
    r = SimpleNamespace(
        everyone=Role(0, "@everyone"),
        plain=Role(1, "plain"),
        bruins=Role(2, "Boston Bruins", 0xFFB81C, bruins_perms),
        booster=Role(3, "Server Booster", 0xF47FFF, managed=True),
        ducks=Role(4, "Anaheim Ducks", 0xF47A38),
        vezina=Role(5, "Vezina", managed=True),
        mod=Role(6, "Moderator", 0x2ECC71, discord.Permissions(moderate_members=True)),
        admin=Role(7, "Bettmens", 0xE74C3C, discord.Permissions(administrator=True)),
    )
    roles = [r.everyone, r.plain, r.bruins, r.booster, r.ducks, r.vezina, r.mod, r.admin]
    guild = SimpleNamespace(
        roles=roles,
        self_role=r.vezina,
        premium_subscriber_role=r.booster,
        me=SimpleNamespace(top_role=r.vezina),
        default_role=r.everyone,
        members=[],
        edit_role_positions=AsyncMock(),
    )
    guild.get_role = lambda rid: next((x for x in roles if x.id == rid), None)
    return guild, r


def member(*roles):
    """Holds @everyone and `roles` (bottom to top)."""
    everyone = Role(0, "@everyone")
    return SimpleNamespace(roles=[everyone, *roles], top_role=roles[-1] if roles else everyone)


def bot():
    return SimpleNamespace(config=Config(), get_cog=lambda name: None, journal=MagicMock())


async def test_preview_changes_nothing():
    guild, r = make_guild(discord.Permissions(kick_members=True))
    interaction = fake_interaction(guild=guild)
    cog = cog_mod.RoleOrder(cast(Any, bot()))
    await cast(Any, cog.role_order.callback)(cog, interaction)
    text = interaction.sent[-1][0]
    assert "@Boston Bruins: Kick Members" in text and "confirm:True" in text
    guild.edit_role_positions.assert_not_awaited()
    r.bruins.edit.assert_not_awaited()


async def test_confirm_strips_then_reorders_in_one_call():
    guild, r = make_guild(discord.Permissions(kick_members=True))
    b = bot()
    interaction = fake_interaction(guild=guild)
    cog = cog_mod.RoleOrder(cast(Any, b))
    await cast(Any, cog.role_order.callback)(cog, interaction, confirm=True)
    r.bruins.edit.assert_awaited_once()
    assert r.bruins.edit.await_args.kwargs["permissions"] == discord.Permissions.none()
    guild.edit_role_positions.assert_awaited_once()
    positions = guild.edit_role_positions.await_args.args[0]
    assert positions == {r.booster: 4, r.ducks: 3, r.bruins: 2, r.plain: 1}
    assert "Roles reordered, 1 team role(s) stripped" in interaction.sent[-1][0]
    kind = b.journal.write.call_args.args[0]
    data = b.journal.write.call_args.kwargs
    assert kind == "role_order" and data["stripped"] == ["Boston Bruins"] and data["moved"]


async def test_failed_strip_reorders_nothing():
    guild, r = make_guild(discord.Permissions(kick_members=True))
    # Bruins below plain: the plan (assuming the strip) would move it above
    guild.roles[1:3] = [r.bruins, r.plain]
    r.bruins.edit.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    lines = await cog_mod.execute(bot(), guild)
    guild.edit_role_positions.assert_not_awaited()  # still holds Kick Members
    assert any("Couldn't remove @Boston Bruins's permissions" in line for line in lines)
    assert any("Role order unchanged" in line for line in lines)


async def test_moderating_member_top_role_is_pinned():
    """A member with plain (Kick Members) under Boston Bruins has Bruins as top
    role: moving Bruins above Server Booster would let them act on boosters."""
    guild, r = make_guild()
    guild.roles[1:5] = [r.plain, r.booster, r.bruins, r.ducks]
    r.plain.permissions = discord.Permissions(kick_members=True)
    assert cog_mod.guild_plan(guild, Config()).changed  # Server Booster above the teams
    guild.members = [member(r.plain, r.bruins), member(r.ducks)]
    p = cog_mod.guild_plan(guild, Config())
    assert {x.name for x in p.pinned} == {"Boston Bruins", "plain"} and not p.changed
    assert await cog_mod.role_order_step(bot(), cast(Any, guild)) is not None  # the note
    guild.edit_role_positions.assert_not_awaited()


async def test_powers_from_a_stripped_team_role_pin_nothing():
    guild, r = make_guild(discord.Permissions(kick_members=True))
    guild.members = [member(r.bruins), member(r.plain, r.ducks)]
    assert cog_mod.guild_plan(guild, Config()).pinned == ()
    await cog_mod.execute(bot(), guild)
    positions = guild.edit_role_positions.await_args.args[0]
    assert positions == {r.booster: 4, r.ducks: 3, r.bruins: 2, r.plain: 1}


async def test_ordered_guild_needs_nothing():
    guild, r = make_guild()
    guild.roles[1:5] = [r.plain, r.bruins, r.ducks, r.booster]
    b = bot()
    assert await cog_mod.role_order_step(b, cast(Any, guild)) is None
    guild.edit_role_positions.assert_not_awaited()
    b.journal.write.assert_not_called()


async def test_refused_reorder_is_reported():
    guild, _ = make_guild()
    guild.edit_role_positions.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    line = await cog_mod.role_order_step(bot(), cast(Any, guild))
    assert line is not None and "refused the new role order" in line


async def test_misplaced_admin_is_a_note_in_setup():
    guild, r = make_guild()
    # Bettmens below the bot
    guild.roles[:] = [r.everyone, r.admin, r.plain, r.bruins, r.booster, r.ducks, r.vezina, r.mod]
    line = await cog_mod.role_order_step(bot(), cast(Any, guild))
    assert line is not None and "Drag @Bettmens above @Vezina yourself" in line


def test_a_second_moderator_role_is_ordered_as_a_moderator_role():
    """`[roles] moderator_ids`: below the bot, it goes first (above the boosters
    and the teams), and it gets the "drag it above the bot" note."""
    guild, _ = make_guild()
    senior = Role(9, "Senior Mods", 0x123456)
    guild.roles.insert(1, senior)  # at the bottom
    cfg = Config(roles=RolesConfig(moderator_id=6, moderator_ids=(9,)))
    p = cog_mod.guild_plan(guild, cfg)
    below_bot = [x.name for x in p.target if x.id in p.movable]
    assert below_bot[0] == "Senior Mods"
    assert "⚠️ Drag @Senior Mods above @Vezina yourself (Server Settings → Roles)." in p.notes


async def test_non_admins_are_refused():
    interaction = fake_interaction(guild=make_guild()[0])
    interaction.user = SimpleNamespace(
        id=1, guild=SimpleNamespace(owner_id=2), guild_permissions=discord.Permissions.none()
    )
    check = cast(Any, cog_mod.RoleOrder.role_order.checks[0])
    assert await check(interaction) is False
    assert "administrators" in interaction.sent[-1][0]


def test_runs_last_in_setup():
    cog = cog_mod.RoleOrder(cast(Any, bot()))
    other = SimpleNamespace(setup_steps=((60, AsyncMock()),))
    steps = collect_steps(SimpleNamespace(cogs={"a": cog, "b": other}))
    assert steps[-1] is cog_mod.role_order_step
