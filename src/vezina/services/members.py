"""Member role changes in as few Discord requests as possible, and who took a
role off, from the audit log."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import discord

log = logging.getLogger(__name__)
REMOVER_LOOKBACK = timedelta(minutes=2)  # audit entries older than this are another removal
OFFLINE_REMOVALS_SCAN = 200  # newest role-update audit entries offline_role_removers reads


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


async def role_remover(member: Any, role: Any) -> int | None:
    """Who just took `role` off `member`, from the audit log; None if it can't
    tell (no View Audit Log, or no recent entry)."""
    since = datetime.now(UTC) - REMOVER_LOOKBACK
    try:
        async for entry in member.guild.audit_logs(
            limit=10, action=discord.AuditLogAction.member_role_update
        ):
            if entry.created_at < since:
                break
            removed = getattr(entry.before, "roles", None) or ()
            target = getattr(entry.target, "id", None)
            if target == member.id and any(r.id == role.id for r in removed):
                return entry.user_id
    except discord.HTTPException:
        log.debug("could not read the audit log for a role removal", exc_info=True)
    return None


def _never(removed: Sequence[Any]) -> bool:
    return False


async def offline_role_removers(
    guild: Any,
    role_ids: Collection[int],
    user_ids: set[int],
    me: int | None,
    skip: Callable[[Sequence[Any]], bool] = _never,
) -> dict[int, int]:
    """{member: remover} for those of `user_ids` whose latest change of a role
    in `role_ids`, among the OFFLINE_REMOVALS_SCAN newest role updates in the
    audit log, is someone other than `me` (the bot) taking it off: not an add,
    nor an entry whose removed roles `skip` rejects. Empty without View Audit Log."""
    latest: dict[int, int | None] = {}  # member -> remover, None: not counted
    try:
        async for entry in guild.audit_logs(
            limit=OFFLINE_REMOVALS_SCAN, action=discord.AuditLogAction.member_role_update
        ):
            target = getattr(entry.target, "id", None)
            removed = getattr(entry.before, "roles", None) or ()
            added = getattr(entry.after, "roles", None) or ()
            touched = any(r.id in role_ids for r in (*removed, *added))
            if target not in user_ids or target in latest or not touched:
                continue  # newest first: only their latest change of the role counts
            taken = not any(r.id in role_ids for r in added)
            by_someone = entry.user_id not in (None, me)
            latest[target] = entry.user_id if taken and by_someone and not skip(removed) else None
    except discord.HTTPException:
        log.debug("could not read the audit log for role removals", exc_info=True)
    return {uid: by for uid, by in latest.items() if by is not None}
