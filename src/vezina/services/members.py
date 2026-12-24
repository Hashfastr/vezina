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

    Both decisions read `member.roles`, which discord.py updates only when the
    gateway's member update arrives, not when a request returns. So never call
    this right after another role change of the same member: the full list
    would undo it. Fold that change into this one instead (cogs.exile.release
    takes Exiled off in the restore's request), or send atomic changes
    (cogs.roles swaps team roles that way).
    """
    held = list(member.roles)
    add = _unique(r for r in add if r not in held)
    remove = _unique(r for r in remove if r in held)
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


def _unique(roles: Iterable[Any]) -> list[Any]:
    out: list[Any] = []
    for role in roles:
        if role not in out:
            out.append(role)
    return out
