"""/setup: build or repair the server layout from the declarative spec.

Thin Discord layer over vezina.layout: snapshot the guild, reconcile, apply the
actions, then run the extra setup steps declared by loaded cogs (collect_steps).
One run at a time (services.setup_lock, shared with /cutover run): a second one
is refused.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina.cutover import store as cutover_store
from vezina.cutover.role_guard import team_role_refusal
from vezina.cutover.team_roles import RoleRename, team_role_renames
from vezina.layout.materialize import (
    PermissionOverwrites,
    SpecRoles,
    bot_flags,
    granted_flags,
    guild_roles,
    materialize,
)
from vezina.layout.reconcile import (
    Action,
    ArchiveChannel,
    CreateCategory,
    CreateChannel,
    CreateRole,
    DeleteCategory,
    GuildSnapshot,
    MoveChannel,
    RenameCategory,
    RenameChannel,
    SyncOverwrites,
    SyncRoleColour,
    SyncRoleMentionable,
    SyncRolePermissions,
    reconcile,
)
from vezina.layout.spec import Overwrites, build_spec, settable_overwrites
from vezina.modlog import record
from vezina.permissions import ADMIN, permission_labels
from vezina.services.archive import MOVABLE_CHANNELS, MovableChannel, archive_channel
from vezina.services.emojis import EmojiSlotsError, ensure_team_emojis
from vezina.services.guild import cache_shows, live_channels
from vezina.services.replies import reply_late
from vezina.services.setup_lock import SETUP_RUNNING, setup_lock
from vezina.services.text import join_lines

if TYPE_CHECKING:
    from vezina.bot import Vezina
    from vezina.config import Config
    from vezina.db import Database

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


def shared_flags(roles: list[discord.Role]) -> frozenset[str]:
    """The permissions every one of `roles` holds (the moderator name stands for
    several roles: SyncRolePermissions is due while one of them lacks a flag)."""
    first, *rest = (granted_flags(role.permissions) for role in roles)
    return first.intersection(*rest)


def snapshot_guild(guild: discord.Guild, config: Config) -> GuildSnapshot:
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
    role_perms = {name: shared_flags(found) for name, found in by_name.items()}
    role_colours = {name: found[0].colour.value for name, found in by_name.items()}
    # whether staff roles may be mentioned is the server's choice
    unmentionable = {
        name
        for name, found in by_name.items()
        if name != config.roles.moderator and not all(r.mentionable for r in found)
    }
    if config.roles.moderator_role_ids:
        # the configured staff roles are the server's own: keep their colours,
        # and create none even when none of them is in the guild: a fresh
        # "Moderator" would get staff access nobody configured
        # (missing_moderator_notes names the missing IDs)
        role_colours.pop(config.roles.moderator, None)
        roles.add(config.roles.moderator)
    return GuildSnapshot(roles, categories, locations, role_perms, role_colours, unmentionable)


def missing_moderator_notes(guild: discord.Guild, config: Config) -> list[str]:
    """A note for each configured moderator role ID the guild has no role for:
    /setup never creates one (a new role would get staff access nobody configured)."""
    notes = []
    for role_id in config.roles.moderator_role_ids:
        if guild.get_role(role_id) is None:
            log.warning("moderator role %s not in the guild; not creating it", role_id)
            notes.append(
                f"⚠️ No role has the moderator role ID {role_id} (`[roles]` in config.toml): "
                "it gets no moderator access and /setup doesn't create one. Fix the ID."
            )
    return notes


class Applier:
    """Applies reconcile actions to a guild, tracking what it creates by name.
    The moderator name stands for every moderator role (`guild_roles`): its
    overwrites, permissions and colour go to each of them."""

    def __init__(self, guild: discord.Guild, config: Config, db: Database | None = None) -> None:
        self.guild = guild
        self.config = config
        self.db = db  # archive rows (ArchiveChannel)
        self.notes: list[str] = []  # what an admin must do by hand
        self.bot_flags = bot_flags(guild)
        # overwrite flags left out because the bot doesn't hold them
        self.unsettable: set[str] = set()
        self.roles: SpecRoles = guild_roles(guild, config)
        self.categories = {c.name: c for c in guild.categories}
        # every non-category channel is movable; the filter only narrows the type
        self.channels: dict[str, MovableChannel] = {
            c.name: c for c in live_channels(guild) if isinstance(c, MOVABLE_CHANNELS)
        }
        # ids of the channels this run moved, renamed into another category or
        # archived: the guild cache shows them where they were until Discord's
        # update arrives (DeleteCategory must not count them as left behind)
        self.departed: set[int] = set()

    def _ow(self, mapping: Overwrites) -> PermissionOverwrites:
        # an install invited before the spec used a flag (Use External Apps) gets
        # the rest of the overwrite rather than a 403 for the whole sync
        mapping, missing = settable_overwrites(mapping, self.bot_flags)
        if missing - self.unsettable:
            log.warning("bot lacks %s: left out of channel overwrites", sorted(missing))
        self.unsettable |= missing
        return materialize(mapping, self.roles, self.guild.self_role)

    def unsettable_note(self) -> str | None:
        if not self.unsettable:
            return None
        flags = permission_labels(self.unsettable)
        return (
            f"⚠️ Give the bot's role {flags} (Server Settings → Roles) and re-run /setup: "
            "without it, /setup can't set it in channel permissions."
        )

    async def apply(self, action: Action) -> bool:
        """Apply one action. Returns False when nothing needed changing."""
        g = self.guild
        match action:
            case CreateRole(name, color, hoist, mentionable):
                created = await g.create_role(
                    name=name,
                    colour=discord.Colour(color),
                    # explicit for clarity (discord.py sends none by default too): spec
                    # roles hold only what SyncRolePermissions grants, team roles nothing
                    permissions=discord.Permissions.none(),
                    hoist=hoist,
                    mentionable=mentionable,
                    reason=REASON,
                )
                self.roles[name] = [created]
            case CreateCategory(name, ow):
                self.categories[name] = await g.create_category(
                    name, overwrites=self._ow(ow), reason=REASON
                )
            case RenameCategory(former, name, ow):
                category = self.categories.pop(former)
                await category.edit(
                    name=name, overwrites=self._merged(category, ow)[1], reason=REASON
                )
                self.categories[name] = category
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
            case SyncRoleMentionable(name):
                return await self._make_mentionable(name)
            case SyncRolePermissions(name, wanted):
                return await self._grant(name, wanted)
            case MoveChannel(name, category, ow):
                channel = self.channels[name]
                await channel.edit(
                    category=self.categories[category],
                    overwrites=self._merged(channel, ow)[1],
                    reason=REASON,
                )
                self.departed.add(channel.id)
            case RenameChannel():
                return await self._rename(action)
            case ArchiveChannel():
                return await self._archive(action)
            case DeleteCategory(name):
                return await self._delete_category(name)
            case SyncOverwrites(name, is_category, ow):
                target = (self.categories if is_category else self.channels)[name]
                changed, merged = self._merged(target, ow)
                if not changed:
                    return False
                await target.edit(overwrites=merged, reason=REASON)
        return True

    def _channel_in(self, name: str, category: str) -> MovableChannel | None:
        """The live channel `name` in `category` (`channels` keeps one channel
        per name: maybe a namesake elsewhere)."""
        return next(
            (
                c
                for c in live_channels(self.guild)
                if isinstance(c, MOVABLE_CHANNELS)
                and c.name == name
                and getattr(c.category, "name", None) == category
            ),
            None,
        )

    async def _rename(self, action: RenameChannel) -> bool:
        """Rename the channel under its former name where the action found it,
        moving it into the action's category in the same edit when it moved."""
        moved = bool(action.former_category) and action.former_category != action.category
        channel = self._channel_in(action.former_name, action.former_category or action.category)
        if channel is None:  # gone since the snapshot
            return False
        overwrites = self._merged(channel, action.overwrites)[1]
        if moved:
            await channel.edit(
                name=action.name,
                category=self.categories[action.category],
                overwrites=overwrites,
                reason=REASON,
            )
            self.departed.add(channel.id)
        else:
            await channel.edit(name=action.name, overwrites=overwrites, reason=REASON)
        if self.channels.get(action.former_name) is channel:
            del self.channels[action.former_name]
        self.channels[action.name] = channel
        return True

    async def _archive(self, action: ArchiveChannel) -> bool:
        """Archive the retired channel in its old category, kept (never pruned)."""
        channel = self._channel_in(action.name, action.category)
        if channel is None:  # gone since the snapshot
            return False
        if self.db is None:
            raise RuntimeError("ArchiveChannel needs the database (apply_actions db=)")
        await archive_channel(
            self.guild,
            channel,
            self.db,
            config=self.config,
            reason=f"{REASON}: #{action.name} is no longer in the layout",
            keep=True,
        )
        self.departed.add(channel.id)
        if self.channels.get(action.name) is channel:
            del self.channels[action.name]
        return True

    async def _delete_category(self, name: str) -> bool:
        """Delete the retired category `name` once nothing is left in it (what
        this run moved or archived out of it counts as gone); otherwise note
        what is left, for an admin to move or archive by hand."""
        category = self.categories.get(name)
        if category is None:
            return False
        left = [
            c
            for c in self.guild.channels
            if not isinstance(c, discord.CategoryChannel)
            and c.category is category
            and c.id not in self.departed
        ]
        if left:
            listed = ", ".join(f"#{c.name}" for c in left)
            self.notes.append(
                f"⚠️ The {name} category is no longer used but still holds {listed}: "
                "move them elsewhere or into Archive, then rerun /setup to delete it."
            )
            return False
        await category.delete(reason=f"{REASON}: the {name} category is no longer used")
        del self.categories[name]
        return True

    async def _make_mentionable(self, name: str) -> bool:
        changed = False
        for role in self.roles.get(name, []):
            if role.mentionable:
                continue
            try:
                await role.edit(mentionable=True, reason=REASON)
                changed = True
            except discord.Forbidden:  # the role sits above the bot's
                self.notes.append(
                    f'⚠️ Turn on "Allow anyone to @mention this role" for the {role.name} '
                    "role yourself (Server Settings → Roles)."
                )
        return changed

    async def _recolour(self, name: str, color: int) -> bool:
        changed = False
        for role in self.roles.get(name, []):
            try:
                await role.edit(colour=discord.Colour(color), reason=REASON)
                changed = True
            except discord.Forbidden:  # the role sits above the bot's
                self.notes.append(
                    f"⚠️ Set the {role.name} role's colour to #{color:06X} yourself "
                    "(Server Settings → Roles)."
                )
        return changed

    async def _grant(self, name: str, wanted: frozenset[str]) -> bool:
        """Add `wanted` to every role `name` stands for (see `_grant_role`)."""
        changed = False
        for role in self.roles.get(name, []):
            changed = await self._grant_role(role, wanted) or changed
        return changed

    async def _grant_role(self, role: discord.Role, wanted: frozenset[str]) -> bool:
        """Add the flags of `wanted` the bot may grant (Discord only lets it grant
        permissions it holds itself); note the rest for an admin."""
        held = granted_flags(role.permissions)
        grant = wanted - held if self.bot_flags is None else (wanted - held) & self.bot_flags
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
            flags = permission_labels(manual)
            self.notes.append(
                f"⚠️ Give the {role.name} role {flags} yourself (Server Settings → Roles)."
            )
        return changed

    def _merged(self, target: Any, ow: Overwrites) -> tuple[bool, PermissionOverwrites]:
        """(whether the role overwrites differ, the overwrites to set). The spec
        owns role overwrites only, every moderator role's included (each gets the
        moderator's overwrite). Member overwrites (team-mod grants, team and
        /skrum mutes, the bot's Archive access, manual per-user tweaks) are kept
        as they are."""
        current = target.overwrites
        wanted = self._ow(ow)
        roles = {t: o for t, o in current.items() if isinstance(t, discord.Role)}
        members = {t: o for t, o in current.items() if not isinstance(t, discord.Role)}
        return roles != wanted, {**members, **wanted}


class LayoutError(Exception):
    """Discord refused a layout action; later actions may depend on it."""

    def __init__(self, action: Action, exc: discord.HTTPException, counts: Counter[str]) -> None:
        self.counts = counts
        what = f"{type(action).__name__} {getattr(action, 'name', '')}".strip()
        super().__init__(f"{what}: {exc.text or exc}")


async def apply_actions(
    guild: discord.Guild,
    actions: list[Action],
    config: Config,
    notes: list[str] | None = None,
    *,
    db: Database | None = None,
) -> Counter[str]:
    """Apply actions in order; count the ones that changed something by type name.
    Steps an admin must take by hand are appended to `notes`. A refused action
    raises LayoutError naming it (with the counts so far). ArchiveChannel needs `db`."""
    applier = Applier(guild, config, db)
    counts: Counter[str] = Counter()
    try:
        for action in actions:
            try:
                changed = await applier.apply(action)
            except discord.HTTPException as exc:
                raise LayoutError(action, exc, counts) from exc
            if changed:
                counts[type(action).__name__] += 1
    finally:
        if notes is not None:
            notes.extend(applier.notes)
            if note := applier.unsettable_note():
                notes.append(note)
    return counts


def summarize(counts: Counter[str], extra: list[str]) -> str:
    """The /setup reply; notes beyond Discord's 2000 characters (one per team role
    above the bot, say) become an "…and N more" line instead of failing the reply."""
    lines = [f"{name}: {n}" for name, n in sorted(counts.items())] or ["Layout already up to date."]
    return join_lines(["**Setup complete**", *lines, *extra])


async def planned_team_roles(bot: Any, guild: discord.Guild) -> list[RoleRename]:
    """The server's own team roles /setup renames (vezina.cutover.team_roles)."""
    roles = [(r.id, r.name) for r in guild.roles if r != guild.default_role and not r.managed]
    return team_role_renames(roles, await cutover_store.team_role_mapping(bot.db))


async def settle_roles(guild: Any, expected: dict[int, str]) -> bool:
    """Wait until the guild cache shows the renamed roles (cache_shows):
    reconcile reads the cache, and a stale one would create a duplicate team role."""

    def renamed() -> bool:
        return all(
            (r := guild.get_role(rid)) is not None and r.name == name
            for rid, name in expected.items()
        )

    return await cache_shows(renamed)


async def settle_channels(guild: Any, renamed: list[str]) -> bool:
    """Wait until the guild cache shows the renamed channels (cache_shows): the
    topic and guide steps find channels in the cache by their new names."""

    def shown() -> bool:
        live = {c.name for c in live_channels(guild)}
        return all(name in live for name in renamed)

    return await cache_shows(shown)


async def adopt_team_roles(bot: Any, guild: discord.Guild) -> tuple[list[str], bool]:
    """Rename the server's own team roles to Vezina's names, keeping their
    members, and strip their permissions (team roles hold none: access comes
    from overwrites). A privileged role is refused (cutover.role_guard): anyone
    can self-assign a team role. Returns (report lines, whether the cache shows
    the renames)."""
    lines: list[str] = []
    expected: dict[int, str] = {}
    for rename in await planned_team_roles(bot, guild):
        role = guild.get_role(rename.role_id)
        if role is None:
            continue
        refusal = team_role_refusal(role, guild, bot.config)
        if refusal is not None:
            lines.append(
                f"⚠️ @{rename.name} not made @{rename.new_name}: {refusal}. "
                f"A new @{rename.new_name} was made instead."
            )
            continue
        try:
            await role.edit(
                name=rename.new_name, permissions=discord.Permissions.none(), reason=REASON
            )
        except discord.HTTPException as exc:
            lines.append(
                f"⚠️ @{rename.name} not renamed to @{rename.new_name} ({exc.text or exc}): "
                f"a new @{rename.new_name} was made instead. To keep @{rename.name}'s "
                "members, move the bot's role above it, delete the new role and rerun."
            )
            continue
        expected[rename.role_id] = rename.new_name
        record(
            bot,
            "team_role_adopted",
            f"🏒 @{rename.name} became team role @{rename.new_name} (permissions cleared)",
            role_id=role.id,
            old_name=rename.name,
            team=rename.team.abbrev,
        )
    if expected:
        lines.insert(0, f"Team roles reused: {len(expected)}")
    return lines, await settle_roles(guild, expected) if expected else True


async def run_setup(bot: Any, guild: discord.Guild, steps: list[SetupStep] | None = None) -> str:
    """Every /setup step, including admin-only ones (team-role adoption, role
    order): callers must have checked the member is an admin (/setup, /cutover run)."""
    steps = collect_steps(bot) if steps is None else steps
    extra, settled = await adopt_team_roles(bot, guild)
    if not settled:  # reconcile would create the renamed roles again
        return join_lines([*extra, "⚠️ Discord is slow to show the renamed roles: rerun /setup."])
    actions = reconcile(build_spec(bot.config), snapshot_guild(guild, bot.config))
    extra.extend(missing_moderator_notes(guild, bot.config))
    try:
        counts = await apply_actions(guild, actions, bot.config, extra, db=bot.db)
    except LayoutError as exc:  # the steps need the layout: rerun once fixed
        log.exception("/setup stopped")
        stop = f"⚠️ Setup stopped at {exc}. Fix that, then rerun /setup."
        return summarize(exc.counts, [*extra, stop])
    renamed = [a.name for a in actions if isinstance(a, RenameChannel)]
    if renamed and not await settle_channels(guild, renamed):
        extra.append(
            "⚠️ Discord is slow to show the renamed channels: rerun /setup for their "
            "topics and guides."
        )
    for step in steps:  # one failing step must not skip the rest (e.g. mute restores)
        try:
            line = await step(bot, guild)
        except Exception as exc:
            log.exception("setup step %s failed", getattr(step, "__name__", step))
            line = f"⚠️ {getattr(step, '__name__', 'step')} failed: {type(exc).__name__}"
        if line:  # one line each: an over-long reply drops whole lines, not whole steps
            extra.extend(line.splitlines())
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
        lock = setup_lock(self.bot)
        if lock.locked():
            await interaction.response.send_message(SETUP_RUNNING, ephemeral=True)
            return
        async with lock:
            await interaction.response.defer(ephemeral=True, thinking=True)
            assert interaction.guild is not None
            try:
                summary = await run_setup(self.bot, interaction.guild, self.steps)
            except Exception as exc:
                log.exception("/setup failed")
                summary = (
                    f"Setup failed part way ({type(exc).__name__}); see the bot log, then rerun."
                )
        await reply_late(interaction, summary)  # a first run can outlive the token


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Setup(bot))
