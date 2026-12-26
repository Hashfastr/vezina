"""/cutover: move an existing server onto Vezina's layout, registered only with
`[bot] setup = true` (setup adds no Cutover cog otherwise; the /setup step
below is a cog of its own, always loaded). Administrators: /cutover
run runs /setup, map/unmap choose which old channels (and their history) take a
Vezina channel's access, and map-role makes a role anyone can self-assign;
moderators may use /cutover plan, unmap-role and swears, which counts the
swear jar from earlier messages: cogs.swearjar.SwearJar.start_backfill.

1. `/cutover map old:#general new:hockey-general` for each old channel that should live
   on as a Vezina channel (history kept). `/cutover unmap` undoes one.
2. `/cutover plan` shows what will happen (vezina.cutover.plan).
3. `/cutover run confirm:True` renames the mapped channels, renames old
   channels whose name a Vezina channel needs to old-<name> (in place), renames
   every old category to old-<name> (kept, even if emptied), then runs /setup, which moves the
   mapped channels home and builds the rest. Every other old channel is left
   where it is, as it is: the owner manages those by hand. Safe to rerun, but
   not while /setup (or another run) is running: that is refused
   (services.setup_lock).

Old channels are otherwise left as they are, with one exception: /setup
denies Unverified and Exiled View Channel on every category and channel outside
Vezina's categories (hide_old_channels_step), so members in onboarding and
exiled members see only what Vezina shows them. Their other permissions stay.

Team roles: /setup renames the server's own team roles to Vezina's names
(vezina.cutover.team_roles), keeping their members; `/cutover map-role` names a
role it can't match by name ("Leafs"). Anyone can self-assign a team role, so
privileged roles are refused (vezina.cutover.role_guard) and an adopted role
loses its permissions. Do it before the first /setup (or
/cutover run): members already in the server are then let in with their team
(cogs.onboarding.grandfather_existing).
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina.cogs.setup import live_channels, parked, planned_team_roles, run_setup
from vezina.cogs.swearjar import COG_NAME as SWEAR_JAR_COG
from vezina.cogs.swearjar import SwearJar
from vezina.cutover import store
from vezina.cutover.plan import (
    AccessCheck,
    Chan,
    Kind,
    Plan,
    describe,
    describe_access,
    legacy_category,
    plan,
    spec_channels,
)
from vezina.cutover.role_guard import team_role_refusal
from vezina.cutover.team_roles import describe_renames
from vezina.layout.spec import build_spec
from vezina.modlog import record
from vezina.nhl.teams import TEAMS, find_team
from vezina.permissions import ADMIN, admin_only, moderator_only
from vezina.services.archive import MOVABLE_CHANNELS
from vezina.services.choices import MAX_CHOICES
from vezina.services.replies import reply_late
from vezina.services.setup_lock import SETUP_RUNNING, setup_lock
from vezina.services.text import NO_PINGS, join_lines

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


def channel_label(channel: Any) -> str:
    if isinstance(channel, discord.CategoryChannel):
        return f"category {channel.name}"
    return f"#{channel.name}"


async def access_check(bot: Any, guild: discord.Guild, p: Plan) -> AccessCheck:
    """What the bot lacks for `p` and the /setup after it: View Channel and
    Manage Channels on every channel and category it renames, plus Manage
    Permissions where /setup then sets the overwrites (adopted channels and
    existing ones named like Vezina's), and a top role above the team roles it
    renames. An Administrator bot passes everything."""
    me = guild.me
    unseen: list[str] = []
    locked: list[str] = []
    seen: set[int] = set()

    def check(channel: Any, overwrites: bool) -> None:
        if channel is None or channel.id in seen:
            return
        seen.add(channel.id)
        perms = channel.permissions_for(me)
        if not perms.view_channel:
            unseen.append(channel_label(channel))
        elif not perms.manage_channels or (overwrites and not perms.manage_roles):
            locked.append(channel_label(channel))

    for a in p.adopt:
        check(guild.get_channel(a.id), True)
    for r in p.renamed:
        check(guild.get_channel(r.id), False)
    old = set(p.renamed_categories)
    for category in guild.categories:
        if category.name in old:
            check(category, False)
    spec = build_spec(bot.config)
    spec_categories = {c.name for c in spec.categories}
    for category in guild.categories:  # /setup takes these over
        if category.name in spec_categories:
            check(category, True)
    kinds = spec_channels(spec)
    renamed = {r.id for r in p.renamed}
    for channel in live_channels(guild):
        if channel.name in kinds and channel.id not in renamed:
            check(channel, True)
    roles = []
    for rename in await planned_team_roles(bot, guild):
        role = guild.get_role(rename.role_id)
        if role is not None and not role.is_assignable():
            roles.append(f"@{role.name}")
    return AccessCheck(tuple(unseen), tuple(locked), tuple(roles))


Expected = dict[int, tuple[str, int | None]]  # channel id -> (name, category id)


async def settle(guild: Any, expected: Expected, tries: int = 40, delay: float = 0.25) -> bool:
    """Wait until the guild cache shows every edit (Discord confirms an edit
    before its gateway event updates the cache). /setup snapshots the cache:
    a stale one would see a hidden #hockey-general still in place, or miss a rename."""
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


async def execute(bot: Any, guild: discord.Guild, p: Plan) -> list[str]:
    """Apply a plan, then /setup. Returns report lines."""
    failed: list[str] = []
    expected: Expected = {}
    renamed: list[int] = []
    for move in p.renamed:  # first: frees the names the mapped channels take
        channel = guild.get_channel(move.id)
        if not isinstance(channel, MOVABLE_CHANNELS):
            continue
        try:
            if channel.name != move.new_name:
                await channel.edit(name=move.new_name, reason=REASON)
            renamed.append(channel.id)
            category_id = channel.category.id if channel.category else None
            expected[channel.id] = (move.new_name, category_id)
        except discord.HTTPException as exc:
            failed.append(f"⚠️ #{channel.name} not renamed to #{move.new_name}: {exc.text or exc}")
    adopted: list[int] = []
    kept: list[str] = []  # "#old → #new": the reply and #mod-log show what was mapped
    for a in p.adopt:
        channel = guild.get_channel(a.id)
        if not isinstance(channel, MOVABLE_CHANNELS):
            continue
        kwargs: dict[str, Any] = {"category": None} if a.parked else {}  # /setup moves it home
        try:
            if channel.name != a.target or kwargs:
                await channel.edit(name=a.target, reason=REASON, **kwargs)
            adopted.append(channel.id)
            kept.append(f"#{a.name} → #{a.target}")
            category_id = None if a.parked or channel.category is None else channel.category.id
            expected[channel.id] = (a.target, category_id)
        except discord.HTTPException as exc:
            failed.append(f"⚠️ #{channel.name} not renamed to #{a.target}: {exc.text or exc}")
    await store.clear_mapping(bot.db, adopted)
    categories = 0
    for name in p.renamed_categories:
        new_name = legacy_category(name)
        for category in [c for c in guild.categories if c.name == name]:
            try:
                await category.edit(name=new_name, reason=REASON)
                categories += 1
            except discord.HTTPException as exc:
                failed.append(f"⚠️ category {name} not renamed to {new_name}: {exc.text or exc}")
    lines = [
        "**Cutover done**",
        f"Kept with history: {len(adopted)}",
        *(f"• {mapping}" for mapping in kept),
        f"Renamed out of the way (left in place): {len(renamed)}",
        f"Left as they are: {p.left_alone}",
        f"Old categories renamed to old-<name>: {categories}",
        *failed,
    ]
    record(
        bot,
        "cutover",
        f"🚚 Cutover: {len(adopted)} kept, {len(renamed)} renamed to old-<name>, "
        f"{p.left_alone} left as they are, {categories} categories renamed to old-<name>"
        + (f"; kept: {', '.join(kept)}" if kept else ""),
        adopted=adopted,
        kept=kept,
        renamed=renamed,
        failed=failed,
    )
    if not await settle(guild, expected):
        return [*lines, "⚠️ Discord is slow to show the changes: run /setup in a minute."]
    try:
        setup_summary = await run_setup(bot, guild)
    except Exception as exc:  # keep the cutover report: that part is done
        log.exception("/setup after /cutover failed")
        return [
            *lines,
            f"⚠️ /setup failed part way ({type(exc).__name__}): see the log, then rerun /setup.",
        ]
    return [*lines, "", setup_summary, "", "Next: `/post announcement` and `/post rules`."]


def outside_layout(guild: discord.Guild, config: Any) -> list[Any]:
    """Categories and channels outside Vezina's categories: the server's old
    ones (and any made by hand since). Archive and Legacy are already hidden."""
    spec = {c.name for c in build_spec(config).categories}
    found: list[Any] = [c for c in guild.categories if c.name not in spec and not parked(c)]
    for channel in live_channels(guild):
        category = channel.category
        if category is None or category.name not in spec:
            found.append(channel)
    return found


async def hide_old_channels_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step: deny Unverified and Exiled View Channel on every category and
    channel outside Vezina's layout. Vezina's categories already deny them, but
    old channels keep their own permissions: anything @everyone sees there,
    members in onboarding (the minor role isn't known yet) and exiled members
    would see too. Every other overwrite is kept. A channel the bot can't edit
    is reported for an admin."""
    roles = [
        r
        for name in (bot.config.roles.unverified, bot.config.roles.exiled)
        if (r := discord.utils.get(guild.roles, name=name)) is not None
    ]
    if not roles:
        return None
    hidden = 0
    failed: list[str] = []
    for target in outside_layout(guild, bot.config):
        overwrites = dict(target.overwrites)
        changed = False
        for role in roles:
            current = overwrites.get(role, discord.PermissionOverwrite())
            if current.view_channel is False:
                continue
            allow, deny = current.pair()
            updated = discord.PermissionOverwrite.from_pair(allow, deny)
            updated.view_channel = False
            overwrites[role] = updated
            changed = True
        if not changed:
            continue
        try:
            await target.edit(overwrites=overwrites, reason="Vezina /setup: hide old channels")
            hidden += 1
        except discord.HTTPException as exc:
            failed.append(f"{channel_label(target)} ({exc.text or exc})")
    lines = [f"Old channels hidden from Unverified and Exiled: {hidden}"] if hidden else []
    if failed:
        lines.append(
            "⚠️ Couldn't hide from Unverified/Exiled (give the bot View Channel and "
            f"Manage Permissions there): {', '.join(failed)[:1500]}"
        )
    return "\n".join(lines) or None


class HideOldChannels(commands.Cog):
    """Loaded whatever `[bot] setup` says: /setup always hides old channels."""

    # after the layout, before onboarding lets anyone in (20, 21) or exile (22)
    setup_steps = ((19, hide_old_channels_step),)  # run by /setup (cogs.setup)


class Cutover(commands.Cog):
    """The /cutover commands, registered only with `[bot] setup = true`."""

    group = app_commands.Group(
        name="cutover",
        description="Move this server's old channels onto Vezina's layout",
        guild_only=True,
        default_permissions=ADMIN,  # per-subcommand visibility isn't possible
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
    @admin_only()  # /cutover run then gives the old channel (and its history) Vezina's access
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
    @admin_only()
    async def unmap(
        self, interaction: discord.Interaction, old: discord.TextChannel | discord.VoiceChannel
    ) -> None:
        removed = await store.remove_mapping(self.bot.db, old.id)
        text = f"{old.mention} unmapped." if removed else f"{old.mention} wasn't mapped."
        await interaction.response.send_message(text, ephemeral=True)

    @group.command(name="map-role", description="Keep an old role (and its members) as a team role")
    @app_commands.describe(old="The old team role", team="The team it is for")
    @admin_only()
    async def map_role(
        self, interaction: discord.Interaction, old: discord.Role, team: str
    ) -> None:
        found = find_team(team)
        if found is None:
            await interaction.response.send_message(f"No NHL team {team!r}.", ephemeral=True)
            return
        assert interaction.guild is not None
        refusal = team_role_refusal(old, interaction.guild, self.bot.config, interaction.user)
        if refusal is not None:
            await interaction.response.send_message(
                f"{old.mention} can't become a team role: {refusal}.",
                ephemeral=True,
                allowed_mentions=NO_PINGS,
            )
            return
        await store.set_team_role(self.bot.db, old.id, found.abbrev)
        await interaction.response.send_message(
            f"{old.mention} will become @{found.name} on the next /setup "
            "(unless that role already exists).",
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )

    @map_role.autocomplete("team")
    async def team_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        low = current.lower()
        found = [t for t in TEAMS if low in t.name.lower() or low in t.abbrev.lower()]
        return [app_commands.Choice(name=t.name, value=t.abbrev) for t in found[:MAX_CHOICES]]

    @group.command(name="unmap-role", description="Forget a /cutover map-role choice")
    @moderator_only()
    async def unmap_role(self, interaction: discord.Interaction, old: discord.Role) -> None:
        removed = await store.remove_team_role(self.bot.db, old.id)
        text = f"{old.mention} unmapped." if removed else f"{old.mention} wasn't mapped."
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_PINGS)

    async def plan_lines(self, guild: discord.Guild) -> tuple[Plan, list[str]]:
        p = await current_plan(self.bot, guild)
        lines = describe(p)
        renames = await planned_team_roles(self.bot, guild)
        roles = describe_renames(renames)
        for rename in renames:
            role = guild.get_role(rename.role_id)
            # a role above the bot's is in the access check's warnings
            if role is None or not role.is_assignable():
                continue
            if refusal := team_role_refusal(role, guild, self.bot.config):
                roles.append(f"⚠️ @{rename.name} won't become @{rename.new_name}: {refusal}")
        access = describe_access(await access_check(self.bot, guild, p))
        return p, [*lines[:-1], *roles, *access, lines[-1]]  # "Then /setup ..." stays last

    @group.command(name="plan", description="Show what /cutover run will do")
    @moderator_only()
    async def show_plan(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        _, lines = await self.plan_lines(interaction.guild)
        await interaction.response.send_message(join_lines(lines), ephemeral=True)

    @group.command(name="run", description="Keep mapped old channels and build the layout")
    @app_commands.describe(confirm="True to go ahead (check /cutover plan first)")
    @admin_only()
    async def run(self, interaction: discord.Interaction, confirm: bool = False) -> None:
        assert interaction.guild is not None
        if not confirm:
            _, lines = await self.plan_lines(interaction.guild)
            lines = [*lines, "Nothing done: rerun with `confirm:True`."]
            await interaction.response.send_message(join_lines(lines), ephemeral=True)
            return
        lock = setup_lock(self.bot)
        if lock.locked():
            await interaction.response.send_message(SETUP_RUNNING, ephemeral=True)
            return
        async with lock:  # planned inside it: a run that just ended changed the guild
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                p = await current_plan(self.bot, interaction.guild)
                lines = await execute(self.bot, interaction.guild, p)
            except Exception as exc:
                log.exception("/cutover run failed")
                lines = [
                    f"Cutover failed part way ({type(exc).__name__}); see the log, then rerun."
                ]
        await reply_late(interaction, join_lines(lines))

    @group.command(name="swears", description="Count the swear jar from earlier messages")
    @moderator_only()
    async def swears(self, interaction: discord.Interaction) -> None:
        cog = self.bot.get_cog(SWEAR_JAR_COG)
        if not isinstance(cog, SwearJar):
            await interaction.response.send_message("The swear jar isn't loaded.", ephemeral=True)
            return
        await cog.start_backfill(interaction)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(HideOldChannels())
    if bot.config.bot.setup:
        await bot.add_cog(Cutover(bot))
