from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from vezina.services.members import change_roles, offline_role_removers, role_remover

EVERYONE = "@everyone"


@dataclass(frozen=True)
class Role:
    name: str


def member(*held, discord_holds=None):
    """A member whose cached roles are `held`; Discord holds `discord_holds`
    (default: the same), which fetch_member returns."""
    roles = [Role(EVERYONE), *map(Role, held)]
    fresh = roles if discord_holds is None else [Role(EVERYONE), *map(Role, discord_holds)]
    guild = SimpleNamespace(
        default_role=Role(EVERYONE),
        fetch_member=AsyncMock(return_value=SimpleNamespace(roles=fresh)),
    )
    return SimpleNamespace(
        id=7,
        roles=roles,
        guild=guild,
        add_roles=AsyncMock(),
        remove_roles=AsyncMock(),
        edit=AsyncMock(),
    )


async def test_nothing_to_change_makes_no_request():
    m = member("A")
    assert not await change_roles(m, [Role("A")], [Role("B")])
    m.add_roles.assert_not_awaited()
    m.remove_roles.assert_not_awaited()
    m.edit.assert_not_awaited()


async def test_single_change_stays_atomic():
    m = member("A")
    assert await change_roles(m, [Role("B"), Role("B")], reason="r")
    m.add_roles.assert_awaited_once_with(Role("B"), reason="r")
    m = member("A")
    assert await change_roles(m, remove=[Role("A")], reason="r")
    m.remove_roles.assert_awaited_once_with(Role("A"), reason="r")
    m.edit.assert_not_awaited()


async def test_several_changes_are_one_request_without_everyone():
    m = member("A", "B", "Keep")
    assert await change_roles(m, [Role("C"), Role("D")], [Role("A"), Role("B")], reason="r")
    m.edit.assert_awaited_once_with(roles=[Role("Keep"), Role("C"), Role("D")], reason="r")
    m.add_roles.assert_not_awaited()
    m.remove_roles.assert_not_awaited()


async def test_cache_alone_decides_no_ops_and_single_changes():
    """No request to fetch the member unless a full role list is sent."""
    m = member("A")
    await change_roles(m, [Role("A")])
    await change_roles(m, [Role("B")])
    m.guild.fetch_member.assert_not_awaited()


async def test_full_list_is_built_from_discord_not_the_stale_cache():
    """vezina-9nf.71: a role given meanwhile (by a moderator, another bot, our
    own last request) that the cache lacks is kept, and one already gone isn't
    sent back."""
    m = member("A", "Gone", discord_holds=["A", "Mod-added"])
    assert await change_roles(m, [Role("C"), Role("D")], [Role("A")], reason="r")
    m.guild.fetch_member.assert_awaited_once_with(7)
    m.edit.assert_awaited_once_with(roles=[Role("Mod-added"), Role("C"), Role("D")], reason="r")


async def test_fresh_roles_shrinking_the_change_to_one_stays_atomic():
    m = member("A", discord_holds=["A", "C"])
    assert await change_roles(m, [Role("C")], [Role("A")], reason="r")
    m.remove_roles.assert_awaited_once_with(Role("A"), reason="r")
    m.edit.assert_not_awaited()
    m = member("A", discord_holds=["C"])
    assert not await change_roles(m, [Role("C")], [Role("A")], reason="r")
    m.edit.assert_not_awaited()


# --- who took a role off (audit log) --------------------------------------------


def audit_log(*entries):
    """guild.audit_logs(...) yielding `entries`, newest first."""

    async def entries_iter(**_kwargs):
        for entry in entries:
            yield entry

    return MagicMock(side_effect=entries_iter)


def role_update(by, target, removed=(), added=(), *, ago=0.0):
    return SimpleNamespace(
        user_id=by,
        target=SimpleNamespace(id=target),
        before=SimpleNamespace(roles=list(removed)),
        after=SimpleNamespace(roles=list(added)),
        created_at=datetime.now(UTC) - timedelta(seconds=ago),
    )


MINOR, GENDER, OTHER = (SimpleNamespace(id=i, name=n) for i, n in ((1, "M"), (2, "G"), (3, "O")))
BOT = 99


async def test_role_remover_reads_recent_entries_only():
    guild = SimpleNamespace(audit_logs=audit_log(role_update(11, 42, [MINOR])))
    member = SimpleNamespace(id=42, guild=guild)
    assert await role_remover(member, MINOR) == 11
    assert await role_remover(member, OTHER) is None
    guild.audit_logs = audit_log(role_update(11, 42, [MINOR], ago=3600))  # another removal
    assert await role_remover(member, MINOR) is None


async def test_offline_role_removers_take_each_members_latest_change():
    guild = SimpleNamespace(
        audit_logs=audit_log(  # newest first
            role_update(11, 1, removed=[MINOR]),  # a moderator took it off
            role_update(12, 2, added=[MINOR]),  # given back since: not a removal
            role_update(11, 2, removed=[MINOR]),
            role_update(BOT, 3, removed=[MINOR]),  # the bot's own
            role_update(11, 4, removed=[MINOR, GENDER]),  # wholesale, when skipped
            role_update(11, 5, removed=[OTHER]),  # another role
            role_update(11, 6, removed=[MINOR]),  # not asked about
        )
    )
    asked = {1, 2, 3, 4, 5}
    assert await offline_role_removers(guild, {MINOR.id}, asked, BOT) == {1: 11, 4: 11}

    def wholesale(removed):
        return any(r.name == "G" for r in removed)

    assert await offline_role_removers(guild, {MINOR.id}, asked, BOT, skip=wholesale) == {1: 11}


async def test_offline_role_removers_without_the_audit_log():
    forbidden = discord.Forbidden(MagicMock(status=403), "Missing Access")
    guild = SimpleNamespace(audit_logs=MagicMock(side_effect=forbidden))
    assert await offline_role_removers(guild, {MINOR.id}, {1}, BOT) == {}
