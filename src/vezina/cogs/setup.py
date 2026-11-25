"""/setup: build or repair the server layout from the declarative spec.

Thin Discord layer over vezina.layout: snapshot the guild, reconcile, apply the
actions, then run the extra setup steps declared by loaded cogs (collect_steps).
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina import names
from vezina.layout.materialize import PermissionOverwrites, guild_roles, materialize
from vezina.layout.reconcile import (
    Action,
    CreateCategory,
    CreateChannel,
    CreateRole,
    GuildSnapshot,
    MoveChannel,
    SyncOverwrites,
    reconcile,
)
from vezina.layout.spec import Overwrites, build_spec
from vezina.services.archive import MOVABLE_CHANNELS, MovableChannel
from vezina.services.emojis import EmojiSlotsError, ensure_team_emojis

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina /setup"
# Extra async steps run after the layout is applied. Each receives (bot, guild)
# and returns a short summary line or None. Cogs contribute steps by declaring a
# class attribute `setup_steps = ((order, step), ...)`; see collect_steps.
SetupStep = Callable[[Any, discord.Guild], Awaitable[str | None]]


async def team_emoji_step(bot: Any, guild: discord.Guild) -> str | None:
    try:
        created = await ensure_team_emojis(guild)
    except EmojiSlotsError as exc:
        return f"Team emojis skipped: {exc}"
    return f"Team emojis created: {created}" if created else None


def collect_steps(bot: Any) -> list[SetupStep]:
    """Team emojis first, then every loaded cog's `setup_steps`, sorted by order.

    Declared on cog classes rather than registered at import time, because
    discord.py's load_extension re-executes modules (import-time registries split).
    """
    declared = [pair for cog in bot.cogs.values() for pair in getattr(cog, "setup_steps", ())]
    return [team_emoji_step, *(step for _, step in sorted(declared, key=lambda p: p[0]))]


def live_channels(guild: discord.Guild) -> list[discord.abc.GuildChannel]:
    """Non-category channels outside Archive. Archived channels count as removed,
    so /setup recreates a fresh channel instead of un-archiving the old one."""
    return [
        ch
        for ch in guild.channels
        if not isinstance(ch, discord.CategoryChannel)
        and (ch.category is None or ch.category.name != names.ARCHIVE)
    ]


def snapshot_guild(guild: discord.Guild, config: Any) -> GuildSnapshot:
    categories: dict[str, dict] = {c.name: {} for c in guild.categories}
    locations: dict[str, str | None] = {}
    for ch in live_channels(guild):
        kind = "voice" if isinstance(ch, discord.VoiceChannel) else "text"
        parent = ch.category.name if ch.category else None
        locations[ch.name] = parent
        if parent is not None:
            categories[parent][ch.name] = kind
    roles = set(guild_roles(guild, config))
    if config.roles.moderator_id and config.roles.moderator not in roles:
        # The configured role is gone: a fresh "Moderator" would get staff access
        # nobody configured, so don't create one. Fix moderator_id instead.
        log.warning("moderator_id %s not in the guild; not creating it", config.roles.moderator_id)
        roles.add(config.roles.moderator)
    return GuildSnapshot(roles, categories, locations)


class Applier:
    """Applies reconcile actions to a guild, tracking what it creates by name."""

    def __init__(self, guild: discord.Guild, config: Any) -> None:
        self.guild = guild
        self.roles = guild_roles(guild, config)
        self.categories = {c.name: c for c in guild.categories}
        # every non-category channel is movable; the filter only narrows the type
        self.channels: dict[str, MovableChannel] = {
            c.name: c for c in live_channels(guild) if isinstance(c, MOVABLE_CHANNELS)
        }

    def _ow(self, mapping: Overwrites) -> PermissionOverwrites:
        return materialize(mapping, self.roles, self.guild.self_role)

    async def apply(self, action: Action) -> bool:
        """Apply one action. Returns False when nothing needed changing."""
        g = self.guild
        match action:
            case CreateRole(name, color, hoist, mentionable):
                self.roles[name] = await g.create_role(
                    name=name,
                    colour=discord.Colour(color),
                    hoist=hoist,
                    mentionable=mentionable,
                    reason=REASON,
                )
            case CreateCategory(name, ow):
                self.categories[name] = await g.create_category(
                    name, overwrites=self._ow(ow), reason=REASON
                )
            case CreateChannel(name, kind, category, topic, ow):
                parent = self.categories[category]
                if kind == "voice":
                    ch = await g.create_voice_channel(
                        name, category=parent, overwrites=self._ow(ow), reason=REASON
                    )
                else:
                    ch = await g.create_text_channel(
                        name, category=parent, topic=topic, overwrites=self._ow(ow), reason=REASON
                    )
                self.channels[name] = ch
            case MoveChannel(name, category, ow):
                channel = self.channels[name]
                await channel.edit(
                    category=self.categories[category],
                    overwrites=self._merged(channel, ow)[1],
                    reason=REASON,
                )
            case SyncOverwrites(name, is_category, ow):
                target = (self.categories if is_category else self.channels)[name]
                changed, merged = self._merged(target, ow)
                if not changed:
                    return False
                await target.edit(overwrites=merged, reason=REASON)
        return True

    def _merged(self, target: Any, ow: Overwrites) -> tuple[bool, PermissionOverwrites]:
        """(whether the role overwrites differ, the overwrites to set). The spec
        owns role overwrites only. Member overwrites (team-mod grants, team and
        /skrum mutes, the bot's Archive access, manual per-user tweaks) are kept
        as they are."""
        current = target.overwrites
        wanted = self._ow(ow)
        roles = {t: o for t, o in current.items() if isinstance(t, discord.Role)}
        members = {t: o for t, o in current.items() if not isinstance(t, discord.Role)}
        return roles != wanted, {**members, **wanted}


async def apply_actions(guild: discord.Guild, actions: list[Action], config: Any) -> Counter[str]:
    """Apply actions in order; count the ones that changed something by type name."""
    applier = Applier(guild, config)
    counts: Counter[str] = Counter()
    for action in actions:
        if await applier.apply(action):
            counts[type(action).__name__] += 1
    return counts


def summarize(counts: Counter[str], extra: list[str]) -> str:
    lines = [f"{name}: {n}" for name, n in sorted(counts.items())] or ["Layout already up to date."]
    return "\n".join(["**Setup complete**", *lines, *extra])


async def run_setup(bot: Any, guild: discord.Guild, steps: list[SetupStep] | None = None) -> str:
    steps = collect_steps(bot) if steps is None else steps
    actions = reconcile(build_spec(bot.config), snapshot_guild(guild, bot.config))
    counts = await apply_actions(guild, actions, bot.config)
    extra = []
    for step in steps:  # one failing step must not skip the rest (e.g. mute restores)
        try:
            line = await step(bot, guild)
        except Exception as exc:
            log.exception("setup step %s failed", getattr(step, "__name__", step))
            line = f"⚠️ {getattr(step, '__name__', 'step')} failed: {type(exc).__name__}"
        if line:
            extra.append(line)
    return summarize(counts, extra)


class Setup(commands.Cog):
    def __init__(self, bot: Vezina, steps: list[SetupStep] | None = None) -> None:
        self.bot = bot
        self.steps = steps  # None: collect from loaded cogs at run time

    @app_commands.command(name="setup", description="Create or repair the server layout")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def setup_command(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        assert interaction.guild is not None
        try:
            summary = await run_setup(self.bot, interaction.guild, self.steps)
        except Exception as exc:
            log.exception("/setup failed")
            summary = f"Setup failed part way ({type(exc).__name__}); see the bot log, then rerun."
        await interaction.followup.send(summary, ephemeral=True)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Setup(bot))
