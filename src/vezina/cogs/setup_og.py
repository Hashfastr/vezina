"""Setup OG cog (temporary): /setup-og gives the OG Blackjack role to every
member in the server when it runs (members who join later don't get it).

Admins only. Creates the role if missing (no permissions, not hoisted, not
mentionable), then gives it one member at a time (discord.py waits out rate
limits), skipping bots, members who already hold it and the exiled; the reply
shows progress, then a summary, and #mod-log gets a line. Safe to rerun.
/setup creates the role too (layout.spec: it opens the freaks voice channels),
so the role stays. Remove the command once it has run: this module,
roles/og_blackjack.py but its OG_BLACKJACK name (layout.spec needs it: move it
there), their tests
(tests/cogs/test_setup_og.py, tests/roles/test_og_blackjack.py), its TIERS
entry in tests/test_command_tiers.py, its README lines (the feature row, the
Administrator tier, the release checklist) and its commands.yml line.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina.exile import store as exile_store
from vezina.modlog import record
from vezina.permissions import ADMIN, admin_only, grants_permissions
from vezina.roles.og_blackjack import (
    OG_BLACKJACK,
    OgRun,
    og_log_line,
    og_progress,
    og_summary,
    og_targets,
)
from vezina.services.replies import reply_late

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)

REASON = "Vezina /setup-og"
PROGRESS_EVERY = 50  # members given the role between progress edits
OG_RUNNING = "/setup-og is already running."
UNKNOWN_ROLE = 10011  # Discord's error code: the role was deleted


async def og_role(guild: discord.Guild) -> tuple[discord.Role | None, bool, str | None]:
    """(role, created, refusal): the OG Blackjack role, made if missing. An
    existing one that grants permissions or that an integration manages is
    refused: it would go to everyone."""
    role = discord.utils.get(guild.roles, name=OG_BLACKJACK)
    if role is None:
        try:
            role = await guild.create_role(
                name=OG_BLACKJACK,
                permissions=discord.Permissions.none(),
                hoist=False,
                mentionable=False,
                reason=REASON,
            )
        except discord.HTTPException as exc:
            log.warning("/setup-og: can't create %s: %s", OG_BLACKJACK, exc)
            return None, False, f"Discord refused to create the {OG_BLACKJACK} role."
        return role, True, None
    if role.managed:
        return None, False, f"the {OG_BLACKJACK} role belongs to an integration."
    if grants_permissions(role):
        refusal = f"the {OG_BLACKJACK} role grants permissions: take them off, then rerun."
        return None, False, refusal
    return role, False, None


async def give_og_role(bot: Any, guild: discord.Guild, report: Any = None) -> OgRun | str:
    """Give every member the role (see og_targets); the run, or why it couldn't
    start. `report(done, total)` is awaited every PROGRESS_EVERY members."""
    role, created, refusal = await og_role(guild)
    if role is None:
        return f"⚠️ Not run: {refusal}"
    if not guild.chunked:  # right after a start a big server's members aren't all cached
        await guild.chunk()
    targets = og_targets(guild.members, role.id, await exile_store.exiled_ids(bot.db))
    run = OgRun(created, 0, targets.holding, targets.exiled)
    for done, member in enumerate(targets.give, 1):
        try:
            await member.add_roles(role, reason=REASON)
        except discord.NotFound as exc:
            if exc.code == UNKNOWN_ROLE:  # deleted meanwhile: every other add would fail
                log.warning("/setup-og: %s deleted mid-run", OG_BLACKJACK)
                run.stopped = f"The {OG_BLACKJACK} role was deleted meanwhile: rerun to make it."
                break
            run.left += 1
        except discord.Forbidden as exc:  # every other member would be refused too
            log.warning("/setup-og: can't give %s: %s", OG_BLACKJACK, exc)
            run.stopped = (
                f"Discord refused to give the role ({exc.text or 'Missing Permissions'}). "
                "Move it below the bot's role (and give the bot Manage Roles), then rerun."
            )
            break
        except discord.HTTPException as exc:
            log.warning("/setup-og: %s not given to %s: %s", OG_BLACKJACK, member.id, exc)
            run.failed += 1
        else:
            run.given += 1
        if report is not None and done % PROGRESS_EVERY == 0:
            await report(done, len(targets.give))
    return run


class SetupOg(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.lock = asyncio.Lock()

    @app_commands.command(
        name="setup-og", description="Give the OG Blackjack role to every member (temporary)"
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(ADMIN)
    @admin_only()
    async def setup_og(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:  # guild_only
            return
        if self.lock.locked():
            await interaction.response.send_message(OG_RUNNING, ephemeral=True)
            return
        async with self.lock:
            await interaction.response.defer(ephemeral=True, thinking=True)

            async def report(done: int, total: int) -> None:
                with contextlib.suppress(discord.HTTPException):  # an expired token
                    await interaction.edit_original_response(content=og_progress(done, total))

            run = await give_og_role(self.bot, guild, report)
            if isinstance(run, OgRun):
                actor = interaction.user.id
                record(
                    self.bot,
                    "setup_og",
                    og_log_line(actor, run),
                    actor_id=actor,
                    created=run.created,
                    given=run.given,
                    holding=run.holding,
                    exiled=run.exiled,
                    left=run.left,
                    failed=run.failed,
                    stopped=run.stopped,
                )
        await reply_late(interaction, og_summary(run) if isinstance(run, OgRun) else run)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(SetupOg(bot))
