"""/cutover: move an existing server onto Vezina's layout (administrators).

1. `/cutover map old:#chat new:general` for each old channel that should live
   on as a Vezina channel (history kept). `/cutover unmap` undoes one.
2. `/cutover plan` shows what will happen (vezina.cutover.plan).
3. `/cutover run confirm:True` hides every other old channel in a mods-only
   Legacy category (its permissions and name before are kept in
   legacy_channels), renames the mapped ones, deletes the emptied old
   categories, then runs /setup, which moves the mapped channels home and
   builds the rest. Safe to rerun.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina import names
from vezina.cogs.setup import run_setup
from vezina.cutover import store
from vezina.cutover.plan import Chan, Kind, Plan, describe, plan, spec_channels
from vezina.layout.spec import build_spec
from vezina.modlog import record
from vezina.permissions import ADMIN, moderator_role
from vezina.services.archive import CATEGORY_LIMIT, MOVABLE_CHANNELS, archive_overwrites
from vezina.services.replies import reply_late
from vezina.services.text import join_lines

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina /cutover"


def chan_kind(channel: Any) -> Kind:
    if isinstance(channel, discord.TextChannel):
        return "text"
    if isinstance(channel, discord.VoiceChannel):
        return "voice"
    return "other"


def snapshot(guild: discord.Guild) -> tuple[list[Chan], list[str]]:
    channels = [
        Chan(c.id, c.name, chan_kind(c), c.category.name if c.category else None)
        for c in guild.channels
        if not isinstance(c, discord.CategoryChannel)
    ]
    return channels, [c.name for c in guild.categories]


async def current_plan(bot: Any, guild: discord.Guild) -> Plan:
    channels, categories = snapshot(guild)
    return plan(channels, categories, build_spec(bot.config), await store.mapping(bot.db))


def overwrites_json(channel: Any) -> str:
    """A channel's permission overwrites, for the record."""
    out = {}
    for target, ow in channel.overwrites.items():
        allow, deny = ow.pair()
        out[str(target.id)] = {
            "type": "role" if isinstance(target, discord.Role) else "member",
            "name": getattr(target, "name", None),
            "allow": allow.value,
            "deny": deny.value,
        }
    return json.dumps(out, sort_keys=True)


Expected = dict[int, tuple[str, int | None]]  # channel id -> (name, category id)


async def settle(guild: Any, expected: Expected, tries: int = 40, delay: float = 0.25) -> bool:
    """Wait until the guild cache shows every edit (Discord confirms an edit
    before its gateway event updates the cache). /setup snapshots the cache:
    a stale one would see a hidden #general still in place, or miss a rename."""
    for attempt in range(tries):
        if all(
            (ch := guild.get_channel(cid)) is not None
            and ch.name == name
            and (ch.category.id if ch.category else None) == category
            for cid, (name, category) in expected.items()
        ):
            return True
        if attempt < tries - 1:
            await asyncio.sleep(delay)
    return False


class LegacyShelf:
    """Hands out room in the Legacy categories (50 channels each), making
    'Legacy 2', 'Legacy 3'... as they fill."""

    def __init__(self, guild: discord.Guild, moderator: Any) -> None:
        self.guild, self.moderator = guild, moderator
        self.room: dict[str, int] = {}
        self.categories: dict[str, discord.CategoryChannel] = {}
        for cat in guild.categories:
            if names.is_legacy_category(cat.name):
                self.categories[cat.name] = cat
                self.room[cat.name] = CATEGORY_LIMIT - len(cat.channels)

    async def take(self) -> discord.CategoryChannel:
        index = 0
        while True:
            name = names.legacy_category(index)
            if name not in self.categories:
                self.categories[name] = await self.guild.create_category(
                    name, overwrites=archive_overwrites(self.guild, self.moderator), reason=REASON
                )
                self.room[name] = CATEGORY_LIMIT
            if self.room[name] > 0:
                self.room[name] -= 1
                return self.categories[name]
            index += 1


async def execute(bot: Any, guild: discord.Guild, p: Plan) -> list[str]:
    """Apply a plan, then /setup. Returns report lines."""
    shelf = LegacyShelf(guild, moderator_role(guild, bot.config))
    failed: list[str] = []
    done: set[int] = set()
    expected: Expected = {}
    for move in p.legacy:
        channel = guild.get_channel(move.id)
        if not isinstance(channel, MOVABLE_CHANNELS):
            continue
        category = channel.category.name if channel.category else None
        try:
            await store.remember_legacy(
                bot.db, channel.id, channel.name, category, overwrites_json(channel)
            )
            kwargs: dict[str, Any] = (
                {"name": move.new_name} if move.new_name != channel.name else {}
            )
            shelf_category = await shelf.take()
            await channel.edit(
                category=shelf_category, sync_permissions=True, reason=REASON, **kwargs
            )
            done.add(channel.id)
            expected[channel.id] = (move.new_name, shelf_category.id)
        except discord.HTTPException as exc:
            failed.append(f"⚠️ #{channel.name} not hidden: {exc.text or exc}")
    adopted: list[int] = []
    for a in p.adopt:
        channel = guild.get_channel(a.id)
        if not isinstance(channel, MOVABLE_CHANNELS):
            continue
        kwargs = {"category": None} if a.parked else {}  # /setup moves it home
        try:
            if channel.name != a.target or kwargs:
                await channel.edit(name=a.target, reason=REASON, **kwargs)
            adopted.append(channel.id)
            done.add(channel.id)
            category_id = None if a.parked or channel.category is None else channel.category.id
            expected[channel.id] = (a.target, category_id)
        except discord.HTTPException as exc:
            failed.append(f"⚠️ #{channel.name} not renamed to #{a.target}: {exc.text or exc}")
    await store.clear_mapping(bot.db, adopted)
    deleted: set[int] = set()
    for name in p.empty_categories:
        category = discord.utils.get(guild.categories, name=name)
        if category is None or any(c.id not in done for c in category.channels):
            continue
        try:
            await category.delete(reason=REASON)
            deleted.add(category.id)
        except discord.HTTPException as exc:
            failed.append(f"⚠️ category {name} not deleted: {exc.text or exc}")
    for cid, (name, category_id) in expected.items():  # Discord drops deleted categories
        if category_id in deleted:
            expected[cid] = (name, None)
    lines = [
        "**Cutover done**",
        f"Kept with history: {len(adopted)}",
        f"Hidden in {names.LEGACY}: {len(done) - len(adopted)}",
        f"Old categories deleted: {len(deleted)}",
        *failed,
    ]
    record(
        bot,
        "cutover",
        f"🚚 Cutover: {len(adopted)} kept, {len(done) - len(adopted)} hidden in {names.LEGACY}",
        adopted=adopted,
        hidden=sorted(done - set(adopted)),
        failed=failed,
    )
    if not await settle(guild, expected):
        return [*lines, "⚠️ Discord is slow to show the changes: run /setup in a minute."]
    setup_summary = await run_setup(bot, guild)
    for category in shelf.categories.values():  # below everything /setup made
        try:
            await category.edit(position=len(guild.categories), reason=REASON)
        except discord.HTTPException:
            log.warning("could not move %s to the bottom", category.name)
    return [*lines, "", setup_summary, "", "Next: `/post announcement` and `/post rules`."]


class Cutover(commands.Cog):
    group = app_commands.Group(
        name="cutover",
        description="Move this server's old channels onto Vezina's layout",
        guild_only=True,
        default_permissions=ADMIN,
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    async def target_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        kinds = spec_channels(build_spec(self.bot.config))
        found = [n for n in kinds if current.lower() in n]
        return [app_commands.Choice(name=f"#{n} ({kinds[n]})", value=n) for n in found[:25]]

    @group.command(name="map", description="Keep an old channel (and its history) as a new one")
    @app_commands.describe(old="The old channel", new="The Vezina channel it becomes")
    @app_commands.checks.has_permissions(administrator=True)
    async def map_channel(
        self,
        interaction: discord.Interaction,
        old: discord.TextChannel | discord.VoiceChannel,
        new: str,
    ) -> None:
        new = new.strip().lstrip("#")
        kinds = spec_channels(build_spec(self.bot.config))
        if new not in kinds:
            await interaction.response.send_message(
                f"#{new} isn't a Vezina channel.", ephemeral=True
            )
            return
        kind = chan_kind(old)
        if kind != kinds[new]:
            await interaction.response.send_message(
                f"#{new} is a {kinds[new]} channel; #{old.name} is {kind}.", ephemeral=True
            )
            return
        await store.set_mapping(self.bot.db, old.id, new)
        await interaction.response.send_message(
            f"{old.mention} will become #{new} on `/cutover run`.", ephemeral=True
        )

    map_channel.autocomplete("new")(target_autocomplete)

    @group.command(name="unmap", description="Forget a /cutover map choice")
    @app_commands.checks.has_permissions(administrator=True)
    async def unmap(
        self, interaction: discord.Interaction, old: discord.TextChannel | discord.VoiceChannel
    ) -> None:
        removed = await store.remove_mapping(self.bot.db, old.id)
        text = f"{old.mention} unmapped." if removed else f"{old.mention} wasn't mapped."
        await interaction.response.send_message(text, ephemeral=True)

    @group.command(name="plan", description="Show what /cutover run will do")
    @app_commands.checks.has_permissions(administrator=True)
    async def show_plan(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        p = await current_plan(self.bot, interaction.guild)
        await interaction.response.send_message(join_lines(describe(p)), ephemeral=True)

    @group.command(name="run", description="Hide old channels, keep mapped ones, build the layout")
    @app_commands.describe(confirm="True to go ahead (check /cutover plan first)")
    @app_commands.checks.has_permissions(administrator=True)
    async def run(self, interaction: discord.Interaction, confirm: bool = False) -> None:
        assert interaction.guild is not None
        p = await current_plan(self.bot, interaction.guild)
        if not confirm:
            lines = [*describe(p), "Nothing done: rerun with `confirm:True`."]
            await interaction.response.send_message(join_lines(lines), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            lines = await execute(self.bot, interaction.guild, p)
        except Exception as exc:
            log.exception("/cutover run failed")
            lines = [f"Cutover failed part way ({type(exc).__name__}); see the log, then rerun."]
        await reply_late(interaction, join_lines(lines))


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Cutover(bot))
