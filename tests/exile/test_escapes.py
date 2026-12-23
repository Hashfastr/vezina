from types import SimpleNamespace

import discord

from vezina import names
from vezina.exile.escapes import Escape, describe, escape, member_escapes


def managed(name, *, bot=False, admin=False, is_managed=True):
    return SimpleNamespace(
        name=name,
        managed=is_managed,
        is_bot_managed=lambda: bot,
        permissions=discord.Permissions(administrator=admin),
    )


def channel(name, allows=(), denies=()):
    def overwrites_for(role):
        if role in allows:
            return discord.PermissionOverwrite(view_channel=True)
        if role in denies:
            return discord.PermissionOverwrite(view_channel=False)
        return discord.PermissionOverwrite()

    return SimpleNamespace(name=name, overwrites_for=overwrites_for)


def test_a_member_held_managed_role_allowing_a_view_is_an_escape():
    booster = managed("Server Booster")
    chans = [
        channel("lounge", allows=[booster]),
        channel("general"),
        channel("mods", denies=[booster]),
        channel(names.EXILE, allows=[booster]),  # #exile is theirs anyway
        channel(names.EXILE_CATEGORY, allows=[booster]),
    ]
    assert escape(booster, chans) == Escape("Server Booster", ("lounge",))


def test_unmanaged_bot_and_allowless_roles_are_no_escape():
    lounge_for = [managed("plain", is_managed=False), managed("Bot", bot=True)]
    chans = [channel("lounge", allows=lounge_for)]
    assert all(escape(r, chans) is None for r in lounge_for)
    assert escape(managed("Twitch Sub"), chans) is None


def test_an_administrator_managed_role_sees_everything():
    role = managed("Integration", admin=True)
    found = escape(role, [])
    assert found == Escape("Integration", administrator=True)
    assert found is not None
    assert describe([found]) == "@Integration (Administrator: every channel)"


def test_member_escapes_and_describe():
    booster = managed("Server Booster")
    chans = [channel(f"c{i}", allows=[booster]) for i in range(7)]
    member = SimpleNamespace(roles=[managed("x", is_managed=False), booster])
    found = member_escapes(member, chans)
    assert [e.role for e in found] == ["Server Booster"]
    assert describe(found) == "@Server Booster (#c0, #c1, #c2, #c3, #c4, +2 more)"
