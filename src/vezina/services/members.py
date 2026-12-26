"""Member role changes in as few Discord requests as possible."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


async def change_roles(
    member: Any, add: Iterable[Any] = (), remove: Iterable[Any] = (), reason: str | None = None
) -> bool:
    """Give `member` the `add` roles and take the `remove` roles, skipping ones
    already in place. Returns whether anything changed.

    discord.py's add_roles/remove_roles send one request per role. A single
    change still goes that way (atomic: it can't undo a concurrent change);
    more become one request setting the whole role list.

    `member.roles` is discord.py's cache, updated only when the gateway's member
    update arrives, not when a request returns: a full list built from it would
    undo a change made meanwhile (a moderator's, another bot's, our own last
    request). So the full list is built from the member fetched afresh
    (fresh_roles), one request more. The cache still decides what is a no-op.
    """
    wanted_add, wanted_remove = list(add), list(remove)
    held = list(member.roles)
    add = _unique(r for r in wanted_add if r not in held)
    remove = _unique(r for r in wanted_remove if r in held)
    if len(add) + len(remove) > 1:
        held = await fresh_roles(member)
        add = _unique(r for r in wanted_add if r not in held)
        remove = _unique(r for r in wanted_remove if r in held)
    if len(add) + len(remove) == 1:
        if add:
            await member.add_roles(*add, reason=reason)
        else:
            await member.remove_roles(*remove, reason=reason)
        return True
    if not add and not remove:
        return False
    everyone = member.guild.default_role
    keep = [r for r in held if r not in remove and r != everyone]
    await member.edit(roles=[*keep, *add], reason=reason)
    return True


async def fresh_roles(member: Any) -> list[Any]:
    """The roles Discord holds for `member` now (a request), not the cached
    `member.roles`; raises HTTPException (NotFound if they left)."""
    return list((await member.guild.fetch_member(member.id)).roles)


def _unique(roles: Iterable[Any]) -> list[Any]:
    out: list[Any] = []
    for role in roles:
        if role not in out:
            out.append(role)
    return out
