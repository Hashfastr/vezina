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
    SyncRoleColour,
    SyncRolePermissions,
    reconcile,
)
from vezina.layout.spec import Overwrites, build_spec
from vezina.permissions import ADMIN
from vezina.services.archive import MOVABLE_CHANNELS, MovableChannel
from vezina.services.emojis import EmojiSlotsError, ensure_team_emojis
from vezina.services.replies import reply_late
from vezina.services.text import join_lines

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


def parked(category: Any) -> bool:
    """Whether channels in `category` are set aside: Archive, or Legacy (the
    server's old channels /cutover hid)."""
    name = getattr(category, "name", None)
    return name is not None and (name == names.ARCHIVE or names.is_legacy_category(name))


def live_channels(guild: discord.Guild) -> list[discord.abc.GuildChannel]:
    """Non-category channels outside Archive and Legacy. Archived channels count
    as removed, so /setup recreates a fresh channel instead of un-archiving the
    old one; a Legacy #old-general is never mistaken for #general."""
    return [
        ch
        for ch in guild.channels
        if not isinstance(ch, discord.CategoryChannel) and not parked(ch.category)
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
    by_name = guild_roles(guild, config)
    roles = set(by_name)
    role_perms = {name: granted_flags(role.permissions) for name, role in by_name.items()}
    role_colours = {name: role.colour.value for name, role in by_name.items()}
    if config.roles.moderator_id:
        # the configured staff role is the server's own: keep its colour
        role_colours.pop(config.roles.moderator, None)
    if config.roles.moderator_id and config.roles.moderator not in roles:
        # The configured role is gone: a fresh "Moderator" would get staff access
        # nobody configured, so don't create one. Fix moderator_id instead.
        log.warning("moderator_id %s not in the guild; not creating it", config.roles.moderator_id)
        roles.add(config.roles.moderator)
    return GuildSnapshot(roles, categories, locations, role_perms, role_colours)


def granted_flags(perms: discord.Permissions) -> frozenset[str]:
    return frozenset(flag for flag, on in perms if on)


def permission_label(flag: str) -> str:
    """'manage_guild' -> 'Manage Server' (Discord's names where they differ)."""
    special = {"manage_guild": "Manage Server", "moderate_members": "Timeout Members"}
    return special.get(flag, flag.replace("_", " ").title())


class Applier:
    """Applies reconcile actions to a guild, tracking what it creates by name."""

    def __init__(self, guild: discord.Guild, config: Any) -> None:
        self.guild = guild
        self.notes: list[str] = []  # what an admin must do by hand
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
            case SyncRoleColour(name, color):
                return await self._recolour(name, color)
            case SyncRolePermissions(name, wanted):
                return await self._grant(name, wanted)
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

    async def _recolour(self, name: str, color: int) -> bool:
        role = self.roles.get(name)
        if role is None:
            return False
        try:
            await role.edit(colour=discord.Colour(color), reason=REASON)
        except discord.Forbidden:  # the role sits above the bot's
            self.notes.append(
                f"⚠️ Set the {name} role's colour to #{color:06X} yourself "
                "(Server Settings → Roles)."
            )
            return False
        return True

    async def _grant(self, name: str, wanted: frozenset[str]) -> bool:
        """Add the flags of `wanted` the bot may grant (Discord only lets it grant
        permissions it holds itself); note the rest for an admin."""
        role = self.roles.get(name)
        if role is None:
            return False
        held = granted_flags(role.permissions)
        me = self.guild.me.guild_permissions
        mine = granted_flags(me) if not me.administrator else wanted
        grant = (wanted - held) & mine
        manual = set(wanted - held - grant)
        changed = False
        if grant:
            try:
                await role.edit(
                    permissions=discord.Permissions(**dict.fromkeys(held | grant, True)),
                    reason=REASON,
                )
                changed = True
            except discord.Forbidden:  # the role sits above the bot's
                manual |= grant
        if manual:
            flags = ", ".join(sorted(permission_label(f) for f in manual))
            self.notes.append(f"⚠️ Give the {name} role {flags} yourself (Server Settings → Roles).")
        return changed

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


async def apply_actions(
    guild: discord.Guild, actions: list[Action], config: Any, notes: list[str] | None = None
) -> Counter[str]:
    """Apply actions in order; count the ones that changed something by type name.
    Steps an admin must take by hand are appended to `notes`."""
    applier = Applier(guild, config)
    counts: Counter[str] = Counter()
    for action in actions:
        if await applier.apply(action):
            counts[type(action).__name__] += 1
    if notes is not None:
        notes.extend(applier.notes)
    return counts


def summarize(counts: Counter[str], extra: list[str]) -> str:
    """The /setup reply; notes beyond Discord's 2000 characters (one per team role
    above the bot, say) become an "…and N more" line instead of failing the reply."""
    lines = [f"{name}: {n}" for name, n in sorted(counts.items())] or ["Layout already up to date."]
    return join_lines(["**Setup complete**", *lines, *extra])


async def run_setup(bot: Any, guild: discord.Guild, steps: list[SetupStep] | None = None) -> str:
    steps = collect_steps(bot) if steps is None else steps
    actions = reconcile(build_spec(bot.config), snapshot_guild(guild, bot.config))
    extra: list[str] = []
    counts = await apply_actions(guild, actions, bot.config, extra)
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
    @app_commands.default_permissions(ADMIN)
    @app_commands.checks.has_permissions(administrator=True)
    async def setup_command(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        assert interaction.guild is not None
        try:
            summary = await run_setup(self.bot, interaction.guild, self.steps)
        except Exception as exc:
            log.exception("/setup failed")
            summary = f"Setup failed part way ({type(exc).__name__}); see the bot log, then rerun."
        await reply_late(interaction, summary)  # a first run can outlive the token


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Setup(bot))
