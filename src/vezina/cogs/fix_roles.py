"""/fix-roles: move members off the server's old team roles onto Vezina's, and
delete the old "... News" roles (server moderators). Decisions come from
vezina.roles.fix; without `confirm:True` it only shows the plan."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina.layout.spec import build_spec
from vezina.modlog import record
from vezina.nhl.teams import TEAMS
from vezina.permissions import MODERATOR, moderator_only
from vezina.roles.fix import FixPlan, MemberInfo, RoleInfo, describe_fix, plan_fix
from vezina.roles.selector import set_user_team
from vezina.services.members import change_roles
from vezina.services.replies import reply_late
from vezina.services.text import join_lines

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina /fix-roles"


def below_actor(role: Any, guild: Any, actor: Any) -> bool:
    """Whether `actor` (the moderator running /fix-roles) outranks `role`, or
    owns the server: the bot must not delete or move roles for them that they
    couldn't manage themselves."""
    if getattr(guild, "owner_id", None) == actor.id:
        return True
    return actor.top_role > role


def role_info(role: Any, guild: Any, actor: Any) -> RoleInfo:
    return RoleInfo(
        role.id,
        role.name,
        role.colour.value,
        editable=not role.is_default() and role.is_assignable() and below_actor(role, guild, actor),
    )


def guild_plan(guild: Any, config: Any, actor: Any) -> FixPlan:
    """The plan for `guild`; roles at or above `actor`'s top role are blocked,
    and the configured moderator roles are never touched."""
    unverified = config.roles.unverified
    members = [
        MemberInfo(
            m.id,
            frozenset(r.id for r in m.roles),
            bot=m.bot,
            unverified=any(r.name == unverified for r in m.roles),
        )
        for m in guild.members
    ]
    by_name = {r.name: r.id for r in guild.roles}
    team_roles = {t.abbrev: by_name[t.name] for t in TEAMS if t.name in by_name}
    protected = [r.name for r in build_spec(config).roles]
    roles = (role_info(r, guild, actor) for r in guild.roles)
    # every moderator role by ID: only the main one's name is in the layout
    return plan_fix(roles, members, team_roles, protected, config.roles.moderator_role_ids)


async def execute(bot: Any, guild: Any, p: FixPlan) -> list[str]:
    """Apply `p`: member moves first, then role deletions. Failures are counted
    and reported; the rest still runs, so a rerun picks up what was missed."""
    moved = failed_members = deleted = 0
    failed_roles: list[str] = []
    for move in p.moves:
        member = guild.get_member(move.member_id)
        if member is None:
            continue
        add = discord.utils.get(guild.roles, name=move.add.name) if move.add else None
        remove = [r for rid in move.remove if (r := guild.get_role(rid)) is not None]
        try:
            await change_roles(member, [add] if add else [], remove, reason=REASON)
        except discord.HTTPException as exc:
            log.warning("/fix-roles: member %s: %s", member.id, exc)
            failed_members += 1
            continue
        if move.add is not None:
            await set_user_team(bot.db, member.id, move.add.abbrev)
        moved += 1
    for info in p.delete:
        role = guild.get_role(info.id)
        if role is None:
            continue
        try:
            await role.delete(reason=REASON)
            deleted += 1
        except discord.HTTPException as exc:
            log.warning("/fix-roles: delete @%s: %s", info.name, exc)
            failed_roles.append(f"@{info.name}")
    lines = [f"✅ {moved} member(s) updated, {deleted} role(s) deleted."]
    if failed_members:
        lines.append(f"⚠️ {failed_members} member(s) couldn't be updated (see logs).")
    if failed_roles:
        lines.append("⚠️ Not deleted: " + ", ".join(failed_roles))
    if p.skipped:
        lines.append(f"{len(p.skipped)} member(s) left alone (see the plan: run without confirm).")
    record(
        bot,
        "fix_roles",
        f"🧹 /fix-roles: {moved} member(s) moved to team roles, {deleted} old role(s) deleted",
        moved=moved,
        deleted=deleted,
        roles=[r.name for r in p.delete],
    )
    return lines


class FixRoles(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    @app_commands.command(
        name="fix-roles",
        description="Move members off old team roles onto Vezina's; delete '... News' roles",
    )
    @app_commands.describe(confirm="True to go ahead (run without it first to see the plan)")
    @app_commands.guild_only()
    @app_commands.default_permissions(MODERATOR)
    @moderator_only()
    async def fix_roles(self, interaction: discord.Interaction, confirm: bool = False) -> None:
        guild = interaction.guild
        if guild is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not guild.chunked:
            await guild.chunk()  # every member, or some keep their old roles
        p = guild_plan(guild, self.bot.config, interaction.user)
        lines = describe_fix(p)
        if not confirm:
            tail = "Nothing to do." if p.empty else "Nothing done: rerun with `confirm:True`."
            await reply_late(interaction, join_lines([*lines, tail]))
            return
        if p.empty:
            await reply_late(interaction, join_lines([*lines, "Nothing to do."]))
            return
        try:
            lines = await execute(self.bot, guild, p)
        except Exception as exc:
            log.exception("/fix-roles failed")
            lines = [f"/fix-roles failed part way ({type(exc).__name__}); see the log, then rerun."]
        await reply_late(interaction, join_lines(lines))


async def setup(bot: Vezina) -> None:
    await bot.add_cog(FixRoles(bot))
