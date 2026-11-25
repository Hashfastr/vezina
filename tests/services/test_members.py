from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

from vezina.services.members import change_roles

EVERYONE = "@everyone"


@dataclass(frozen=True)
class Role:
    name: str


def member(*held):
    return SimpleNamespace(
        roles=[Role(EVERYONE), *map(Role, held)],
        guild=SimpleNamespace(default_role=Role(EVERYONE)),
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
