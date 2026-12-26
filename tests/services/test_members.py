from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

from vezina.services.members import change_roles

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
