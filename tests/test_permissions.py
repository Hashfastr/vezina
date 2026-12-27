from types import SimpleNamespace

import discord

from vezina.config import Config, RolesConfig
from vezina.permissions import (
    dangerous_flags,
    granted_summary,
    grants_permissions,
    has_moderator_role,
    is_server_mod,
    moderator_roles,
    outranks,
    permission_label,
    permission_labels,
)


def member(*roles, manage_guild=False, admin=False, uid=1, top=0, owner_id=0):
    return SimpleNamespace(
        id=uid,
        roles=[SimpleNamespace(name=n, id=i) for n, i in roles],
        guild_permissions=SimpleNamespace(manage_guild=manage_guild, administrator=admin),
        top_role=top,
        guild=SimpleNamespace(owner_id=owner_id),
    )


def test_server_mod_by_permission_or_role_name():
    cfg = Config()
    assert is_server_mod(member(admin=True), cfg)
    assert is_server_mod(member(manage_guild=True), cfg)
    assert is_server_mod(member(("Moderator", 9)), cfg)
    assert not is_server_mod(member(("Fan", 9)), cfg)


def test_moderator_role_by_id_ignores_lookalike_names():
    cfg = Config(roles=RolesConfig(moderator_id=77))
    assert is_server_mod(member(("Staff", 77)), cfg)
    assert not is_server_mod(member(("Moderator", 78)), cfg)  # a minted duplicate


def test_every_configured_moderator_role_makes_a_server_mod():
    cfg = Config(roles=RolesConfig(moderator_id=77, moderator_ids=(88, 99)))
    assert is_server_mod(member(("Senior Mods", 88)), cfg)
    assert has_moderator_role(member(("Helpers", 99)), cfg)
    assert is_server_mod(member(("Staff", 77)), cfg)
    assert not is_server_mod(member(("Moderator", 78)), cfg)
    # moderator_ids alone: matched by ID too, never by name
    only_ids = Config(roles=RolesConfig(moderator_ids=(88,)))
    assert is_server_mod(member(("Senior Mods", 88)), only_ids)
    assert not is_server_mod(member(("Moderator", 78)), only_ids)


def guild(*roles):
    found = [SimpleNamespace(name=n, id=i) for n, i in roles]
    by_id = {r.id: r for r in found}
    return SimpleNamespace(roles=found, get_role=by_id.get), by_id


def test_moderator_roles_returns_every_one_the_main_first():
    g, by_id = guild(("Moderator", 1), ("Senior Mods", 88), ("Staff", 77))
    cfg = Config(roles=RolesConfig(moderator_id=77, moderator_ids=(88, 99)))
    assert moderator_roles(g, cfg) == [by_id[77], by_id[88]]  # 99: not in the guild
    assert moderator_roles(g, Config()) == [by_id[1]]  # no IDs: by name
    assert moderator_roles(g, Config(roles=RolesConfig(moderator="Nobody"))) == []


def test_permission_label_uses_discords_names():
    """As Server Settings shows them: the /setup warnings say what to untick."""
    assert permission_label("mention_everyone") == "Mention @everyone"
    assert permission_label("manage_guild") == "Manage Server"
    assert permission_label("moderate_members") == "Timeout Members"
    assert permission_label("view_guild_insights") == "View Server Insights"
    assert permission_label("manage_messages") == "Manage Messages"
    assert permission_labels(["manage_events", "create_events"]) == "Create Events, Manage Events"
    sorted_labels = permission_labels(["manage_guild", "manage_messages"])
    assert sorted_labels == "Manage Messages, Manage Server"


def test_dangerous_flags_and_the_warning_naming_them():
    risky = discord.Permissions(mention_everyone=True, kick_members=True, send_messages=True)
    assert dangerous_flags(risky) == ["kick_members", "mention_everyone"]
    assert granted_summary(risky) == (
        ["kick_members", "mention_everyone"],
        "dangerous permissions (kick_members, mention_everyone)",
    )
    harmless = discord.Permissions(send_messages=True, view_channel=True)
    assert dangerous_flags(harmless) == []
    assert granted_summary(harmless) == ([], "permissions")
    assert grants_permissions(SimpleNamespace(permissions=harmless))
    assert not grants_permissions(SimpleNamespace(permissions=discord.Permissions.none()))


def test_outranks():
    assert outranks(member(top=5), member(top=4))
    assert not outranks(member(top=5), member(top=5))
    assert outranks(member(top=0, uid=3, owner_id=3), member(top=9))


def test_is_admin_by_permission_or_ownership():
    from vezina.permissions import is_admin

    assert is_admin(member(admin=True))
    assert is_admin(member(uid=5, owner_id=5))
    assert not is_admin(member(manage_guild=True))


async def test_moderator_only_check_replies_to_non_moderators():
    from unittest.mock import AsyncMock

    from vezina.permissions import NOT_MODERATOR, moderator_only

    @moderator_only()
    async def command(interaction):  # pragma: no cover - only the check runs
        pass

    [check] = command.__discord_app_commands_checks__
    send = AsyncMock()
    client = SimpleNamespace(config=Config())
    mod = SimpleNamespace(user=member(("Moderator", 9)), client=client)
    fan = SimpleNamespace(
        user=member(("Fan", 9)), client=client, response=SimpleNamespace(send_message=send)
    )
    assert await check(mod)
    assert not await check(fan)
    send.assert_awaited_once_with(NOT_MODERATOR, ephemeral=True)
