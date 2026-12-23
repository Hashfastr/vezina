"""/role-order: put the server's roles in Vezina's order and strip the team
roles' role-level permissions (administrators). Decisions come from
vezina.roles.order; without `confirm:True` it only shows the plan. /setup runs
the same as its last step."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina.modlog import record
from vezina.nhl.teams import TEAMS
from vezina.permissions import ADMIN, is_admin, moderator_role
from vezina.roles.order import (
    HIERARCHY_PERMS,
    RoleInfo,
    RoleOrderPlan,
    describe_order,
    labels,
    plan_role_order,
    with_permissions,
)
from vezina.services.replies import reply_late
from vezina.services.text import join_lines

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina /role-order"
TEAM_NAMES = frozenset(t.name for t in TEAMS)
NOT_ADMIN = "Only administrators can do that."


def role_infos(guild: Any) -> list[RoleInfo]:
    booster = getattr(guild, "premium_subscriber_role", None)
    mine = getattr(guild, "self_role", None)
    return [
        RoleInfo(
            r.id,
            r.name,
            r.colour.value,
            # guild.roles is sorted bottom to top; the index breaks position ties
            # the way Discord does
            position=i,
            managed=bool(r.managed),
            permissions=frozenset(flag for flag, on in r.permissions if on),
            is_bot_role=mine is not None and r.id == mine.id,
            is_booster=booster is not None and r.id == booster.id,
            is_default=r.is_default(),
        )
        for i, r in enumerate(guild.roles)
    ]


def moderating_top_roles(guild: Any, cleared: frozenset[int]) -> frozenset[int]:
    """The top roles of the members whose roles grant a HIERARCHY_PERMS flag:
    Discord compares those, whichever role grants the flag. Computed from the
    member's roles (their guild_permissions, but with `cleared` holding none)."""
    tops: set[int] = set()
    for member in guild.members:
        flags = {
            flag
            for role in member.roles
            if role.id not in cleared
            for flag, on in role.permissions
            if on
        }
        if flags & HIERARCHY_PERMS:
            tops.add(member.top_role.id)
    return frozenset(tops)


def guild_plan(guild: Any, config: Any, cleared: frozenset[int] = frozenset()) -> RoleOrderPlan:
    """The plan for `guild`; `cleared`: role ids just stripped of their permissions
    (the cache may not show that yet). The plan assumes its strip succeeds, so
    the members' powers are counted without the stripped roles' permissions."""
    moderator = moderator_role(guild, config)
    infos = with_permissions(role_infos(guild), cleared)

    def plan(extra_pinned: frozenset[int]) -> RoleOrderPlan:
        return plan_role_order(
            infos,
            bot_top_id=guild.me.top_role.id,
            admin_name=config.roles.admin,
            moderator_id=moderator.id if moderator is not None else 0,
            team_names=TEAM_NAMES,
            extra_pinned=extra_pinned,
        )

    stripped = cleared | {r.id for r in plan(frozenset()).strip}
    return plan(moderating_top_roles(guild, stripped))


async def execute(bot: Any, guild: Any) -> list[str]:
    """Strip the team roles' permissions, then reorder in one bulk call. The
    plan assumes the strip succeeds: when one fails, nothing is reordered."""
    p = guild_plan(guild, bot.config)
    lines: list[str] = []
    cleared: set[int] = set()
    failed = False
    for info in p.strip:
        role = guild.get_role(info.id)
        if role is None:
            continue
        try:
            await role.edit(permissions=discord.Permissions.none(), reason=REASON)
        except discord.HTTPException as exc:
            log.warning("/role-order: strip @%s: %s", info.name, exc)
            lines.append(
                f"⚠️ Couldn't remove @{info.name}'s permissions ({labels(info.permissions)}): "
                "do it yourself (Server Settings → Roles)."
            )
            failed = True
            continue
        cleared.add(info.id)
    if cleared:
        p = guild_plan(guild, bot.config, frozenset(cleared))
    moved = False
    if failed:
        lines.append("⚠️ Role order unchanged: rerun once the team roles hold no permissions.")
    elif p.changed:
        positions = {r: pos for rid, pos in p.positions.items() if (r := guild.get_role(rid))}
        try:
            await guild.edit_role_positions(positions, reason=REASON)
            moved = True
        except discord.HTTPException as exc:
            log.warning("/role-order: reorder: %s", exc)
            lines.append(f"⚠️ Discord refused the new role order ({exc.text or exc}).")
    if moved or cleared:
        what = []
        if moved:
            what.append("roles reordered")
        if cleared:
            what.append(f"{len(cleared)} team role(s) stripped of permissions")
        lines.insert(0, "✅ " + ", ".join(what).capitalize() + ".")
        stripped = [r.name for r in p.current if r.id in cleared]
        record(
            bot,
            "role_order",
            "🔀 Role order: " + "; ".join(what) + (f" ({', '.join(stripped)})" if stripped else ""),
            moved=moved,
            stripped=stripped,
            order=[r.name for r in p.target] if moved else [],
        )
    return [*lines, *p.notes]


async def role_order_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step: the same as `/role-order confirm:True`."""
    lines = await execute(bot, guild)
    return "\n".join(lines) if lines else None


def admin_only() -> Any:
    async def predicate(interaction: discord.Interaction) -> bool:
        if is_admin(interaction.user):
            return True
        await interaction.response.send_message(NOT_ADMIN, ephemeral=True)
        return False

    return app_commands.check(predicate)


class RoleOrder(commands.Cog):
    # last: after the layout created the team roles and the other steps ran
    setup_steps = ((90, role_order_step),)

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    @app_commands.command(
        name="role-order",
        description="Order the roles: admin, moderators, Vezina, boosters, teams, the rest",
    )
    @app_commands.describe(confirm="True to go ahead (run without it first to see the plan)")
    @app_commands.guild_only()
    @app_commands.default_permissions(ADMIN)
    @admin_only()
    async def role_order(self, interaction: discord.Interaction, confirm: bool = False) -> None:
        guild = interaction.guild
        if guild is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        p = guild_plan(guild, self.bot.config)
        if not confirm or p.empty:
            tail = "Nothing to do." if p.empty else "Nothing done: rerun with `confirm:True`."
            await reply_late(interaction, join_lines([*describe_order(p), tail]))
            return
        try:
            lines = await execute(self.bot, guild)
        except Exception as exc:
            log.exception("/role-order failed")
            lines = [
                f"/role-order failed part way ({type(exc).__name__}); see the log, then rerun."
            ]
        await reply_late(interaction, join_lines(lines))


async def setup(bot: Vezina) -> None:
    await bot.add_cog(RoleOrder(bot))
