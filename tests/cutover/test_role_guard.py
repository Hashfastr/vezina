from unittest.mock import MagicMock

import discord

from tests.fakes import fake_guild, fake_member, fake_role
from vezina.config import Config, RolesConfig
from vezina.cutover.role_guard import dangerous_flags, team_role_refusal

CFG = Config()


def caller(guild, above: bool, member_id: int = 7):
    top = MagicMock()
    top.__gt__.return_value = above
    return fake_member(member_id, guild=guild, top=top)


def test_plain_role_may_become_a_team_role():
    leafs = fake_role("Leafs", 11)
    guild = fake_guild(roles=[leafs])
    assert team_role_refusal(leafs, guild, CFG) is None
    assert team_role_refusal(leafs, guild, CFG, caller(guild, above=True)) is None


def test_everyone_and_managed_roles_are_refused():
    bot_role = fake_role("Some Bot", 12)
    bot_role.managed = True
    guild = fake_guild(roles=[bot_role])
    assert team_role_refusal(guild.default_role, guild, CFG) == "it's @everyone"
    assert "managed" in (team_role_refusal(bot_role, guild, CFG) or "")


def test_staff_and_vezina_roles_are_refused():
    staff = fake_role("Staff", 77)
    guild = fake_guild(roles=[staff])
    by_id = Config(roles=RolesConfig(moderator_id=77))
    assert "staff" in (team_role_refusal(staff, guild, by_id) or "")
    for name in ("Bettmens", "Moderator", "Team Moderator", "Exiled", "Unverified"):
        assert "staff" in (team_role_refusal(fake_role(name, 5), guild, CFG) or ""), name


def test_every_moderator_role_is_refused():
    staff, senior = fake_role("Staff", 77), fake_role("Senior Mods", 88)
    guild = fake_guild(roles=[staff, senior])
    cfg = Config(roles=RolesConfig(moderator_id=77, moderator_ids=(88,)))
    assert "staff" in (team_role_refusal(senior, guild, cfg) or "")
    assert "staff" in (team_role_refusal(staff, guild, cfg) or "")


def test_roles_with_dangerous_permissions_are_refused():
    role = fake_role("Leafs", 11)
    role.permissions = discord.Permissions(administrator=True, send_messages=True)
    guild = fake_guild(roles=[role])
    assert team_role_refusal(role, guild, CFG) == "it holds Administrator"
    assert dangerous_flags(discord.Permissions(mention_everyone=True, kick_members=True)) == [
        "kick_members",
        "mention_everyone",
    ]
    assert dangerous_flags(discord.Permissions(send_messages=True, view_channel=True)) == []


def test_roles_above_the_bot_or_the_caller_are_refused():
    role = fake_role("Leafs", 11)
    guild = fake_guild(roles=[role])
    actor = caller(guild, above=False)
    assert team_role_refusal(role, guild, CFG, actor) == "it's at or above your top role"
    guild.owner_id = actor.id  # the owner outranks every role
    assert team_role_refusal(role, guild, CFG, actor) is None
    role.is_assignable.return_value = False
    assert team_role_refusal(role, guild, CFG) == "it's at or above the bot's top role"


def test_roles_whose_overwrites_allow_dangerous_permissions_are_refused():
    """Stripping role-level permissions leaves channel overwrites: Manage
    Messages (or Manage Permissions) in one channel would go to every member
    who picks the team. A View Channel allow alone (an old team channel) passes."""
    from tests.fakes import fake_category, fake_channel

    role = fake_role("Leafs", 11)
    role.permissions = discord.Permissions.none()
    team_chat, mods = fake_channel("leafs-chat"), fake_channel("mod-chat")
    old = fake_category("Old")
    team_chat.overwrites = {role: discord.PermissionOverwrite(view_channel=True)}
    mods.overwrites = {role: discord.PermissionOverwrite(manage_messages=True)}
    old.overwrites = {role: discord.PermissionOverwrite(manage_roles=True)}
    guild = fake_guild(roles=[role], channels=[team_chat])
    assert team_role_refusal(role, guild, CFG) is None
    guild = fake_guild(roles=[role], categories=[old], channels=[team_chat, mods])
    assert team_role_refusal(role, guild, CFG) == (
        "its overwrites allow Manage Messages, Manage Permissions in #Old, #mod-chat"
    )
