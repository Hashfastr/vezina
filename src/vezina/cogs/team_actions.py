"""/team: scoped moderation inside a team category (mute, unmute, purge).

Usable by that team's moderators and by server moderators, only in channels of
a team category. A mute is a member overwrite on the category and each of its
channels denying the flags in vezina.teammods.mutes, merged into whatever
overwrite the member already had. Mutes are stored in team_mutes and lifted by
a 1-minute loop; a /setup step re-applies active mutes after a layout sync.
Every action is logged to #mod-reports (no pings) for server-mod oversight.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.cogs.teammods import holds_team, is_server_mod, team_channels
from vezina.nhl.teams import BY_ABBREV, Team
from vezina.permissions import TEAM_MODERATOR
from vezina.services.loops import survive
from vezina.skrum import store as skrum_store
from vezina.teammods import store
from vezina.teammods.mutes import can_act, due_mutes, merge_overwrite, mute_flags, strip_overwrite

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina team mute"
NO_PINGS = discord.AllowedMentions.none()
VOICE_TYPES = (discord.CategoryChannel, discord.VoiceChannel, discord.StageChannel)


def flags_for(target: Any) -> tuple[str, ...]:
    return mute_flags(voice=isinstance(target, VOICE_TYPES))


async def set_muted(
    guild: Any, team: Team, member: Any, muted: bool, keep: frozenset[int] = frozenset()
) -> None:
    """Add (True) or remove (False) the mute denies for `member` across the team
    category; channels in `keep` are left as they are (another mute covers them)."""
    for target in team_channels(guild, team):
        if target.id in keep:
            continue
        current = target.overwrites_for(member)
        flags = flags_for(target)
        overwrite = merge_overwrite(current, flags) if muted else strip_overwrite(current, flags)
        if (overwrite or discord.PermissionOverwrite()) == current:
            continue  # already in place (e.g. /setup restoring a mute it kept)
        try:
            await target.set_permissions(member, overwrite=overwrite, reason=REASON)
        except discord.NotFound:
            log.warning("channel %s vanished while updating mute for %s", target, member)


async def log_action(guild: Any, text: str) -> None:
    channel = discord.utils.get(guild.text_channels, name=names.MOD_REPORTS)
    if channel is None:
        log.warning("no #%s channel; team action not logged: %s", names.MOD_REPORTS, text)
        return
    await channel.send(text, allowed_mentions=NO_PINGS)


def main_guild(bot: Any) -> Any:
    gid = bot.config.bot.guild_id
    if gid:
        return bot.get_guild(gid)
    return bot.guilds[0] if bot.guilds else None


async def overwrite_target(bot: Any, guild: Any, user_id: int) -> Any:
    """Whom to edit a member overwrite for: the member, or (they left) their User.
    Discord keeps member overwrites after a leave, so a lifted mute must still be
    stripped or it applies again if they rejoin. None if the account is gone."""
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await bot.fetch_user(user_id)
    except discord.NotFound:
        return None


async def unmute_everywhere_but_skrum(bot: Any, guild: Any, team: Team, target: Any) -> None:
    """Strip a team mute, except in channels where a /skrum mute is still running
    (both use the same overwrite flags; lifting one must not lift the other)."""
    skrum_held = await skrum_store.active_channels(bot.db, target.id, datetime.now(UTC))
    await set_muted(guild, team, target, muted=False, keep=frozenset(skrum_held))


async def lift_mute(bot: Any, guild: Any, mute: store.TeamMute) -> None:
    """Remove an expired mute: strip the overwrites (even if the member left), drop the row."""
    team = BY_ABBREV.get(mute.team)
    target = await overwrite_target(bot, guild, mute.user_id)
    if target is not None and team is not None:
        await unmute_everywhere_but_skrum(bot, guild, team, target)
    await store.remove_mute(bot.db, mute.team, mute.user_id)
    if team is not None:
        await log_action(guild, f"[{team.name}] Mute of <@{mute.user_id}> expired.")


async def restore_mutes_step(bot: Any, guild: Any) -> str | None:
    """/setup step: re-apply active team mutes that a layout sync may have reset."""
    now = datetime.now(UTC)
    restored = 0
    for mute in await store.all_mutes(bot.db):
        member = guild.get_member(mute.user_id)
        team = BY_ABBREV.get(mute.team)
        if member is None or team is None or mute in due_mutes([mute], now):
            continue
        await set_muted(guild, team, member, muted=True)
        restored += 1
    return f"Team mutes restored: {restored}" if restored else None


class TeamActions(commands.Cog):
    setup_steps = ((50, restore_mutes_step),)  # run by /setup, see cogs.setup.collect_steps
    group = app_commands.Group(
        name="team",
        description="Team moderator actions in a team category",
        guild_only=True,
        default_permissions=TEAM_MODERATOR,  # their category's overwrite (see permissions)
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.expire_mutes.start()

    async def cog_unload(self) -> None:
        self.expire_mutes.cancel()

    async def reply(self, interaction: discord.Interaction, text: str) -> None:
        await interaction.response.send_message(text, ephemeral=True)

    async def authorize(self, interaction: discord.Interaction, target: Any = None) -> Team | None:
        """The team for the current channel if the invoker may act (on `target`); else replies."""
        team = await store.team_for_channel(interaction.channel)
        if team is None:
            await self.reply(interaction, "Use this inside a team category.")
            return None
        db, config, user = self.bot.db, self.bot.config, interaction.user
        # a team moderator must still hold the team role (it is self-assigned and
        # can be swapped; the team_mods row alone is not enough)
        error = can_act(
            await store.is_team_mod(db, user.id, team.abbrev) and holds_team(user, team),
            is_server_mod(user, config),
            target_is_self=target is not None and target.id == user.id,
            target_is_bot=target is not None and target.bot,
            target_is_server_mod=target is not None and is_server_mod(target, config),
            target_is_team_mod=target is not None
            and await store.is_team_mod(db, target.id, team.abbrev),
        )
        if error:
            await self.reply(interaction, error)
            return None
        return team

    @group.command(name="mute", description="Mute a member in this team category")
    @app_commands.describe(member="Who to mute", minutes="Duration (max 7 days)", reason="Why")
    async def mute(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        minutes: app_commands.Range[int, 1, 10080],
        reason: app_commands.Range[str, 1, 300],
    ) -> None:
        team = await self.authorize(interaction, member)
        if team is None:
            return
        channel: Any = interaction.channel  # a team text channel: authorize() checked
        await interaction.response.defer(ephemeral=True)
        expires = datetime.now(UTC) + timedelta(minutes=minutes)
        await set_muted(interaction.guild, team, member, muted=True)
        by_server_mod = is_server_mod(interaction.user, self.bot.config)
        mute = await store.set_mute(self.bot.db, team.abbrev, member.id, expires, by_server_mod)
        expires = datetime.fromisoformat(mute.expires_at)  # a re-mute never shortens one
        until = f"<t:{int(expires.timestamp())}:R>"
        await channel.send(
            f"{member.mention} has been muted in {team.name} channels until {until}.",
            allowed_mentions=NO_PINGS,
        )
        await log_action(
            interaction.guild,
            f"[{team.name}] {interaction.user.mention} muted {member.mention} for "
            f"{minutes} min: {reason}",
        )
        await interaction.followup.send(f"Muted {member} until {until}.", ephemeral=True)

    @group.command(name="unmute", description="Lift a mute in this team category")
    @app_commands.describe(member="Who to unmute")
    async def unmute(self, interaction: discord.Interaction, member: discord.Member) -> None:
        team = await self.authorize(interaction, member)  # e.g. a team mod can't unmute self
        if team is None:
            return
        current = await store.get_mute(self.bot.db, team.abbrev, member.id)
        if (
            current
            and current.by_server_mod
            and not is_server_mod(interaction.user, self.bot.config)
        ):
            return await self.reply(
                interaction, "A server moderator muted them; ask a server moderator to unmute."
            )
        await interaction.response.defer(ephemeral=True)
        await unmute_everywhere_but_skrum(self.bot, interaction.guild, team, member)
        existed = await store.remove_mute(self.bot.db, team.abbrev, member.id)
        await log_action(
            interaction.guild, f"[{team.name}] {interaction.user.mention} unmuted {member.mention}."
        )
        note = "" if existed else " (no active mute was recorded)"
        await interaction.followup.send(f"Unmuted {member}{note}.", ephemeral=True)

    @group.command(name="purge", description="Delete recent messages in this team channel")
    @app_commands.describe(count="How many recent messages to scan", member="Only this author")
    async def purge(
        self,
        interaction: discord.Interaction,
        count: app_commands.Range[int, 1, 100],
        member: discord.Member | None = None,
    ) -> None:
        # `member` only filters whose messages go: any author may be filtered by
        # (yourself, a bot, another team mod), so authorize() gets no target and
        # its mute refusals don't apply. Only server mods' messages are off limits.
        team = await self.authorize(interaction)
        if team is None:
            return
        config = self.bot.config
        privileged = is_server_mod(interaction.user, config)
        if member is not None and not privileged and is_server_mod(member, config):
            return await self.reply(
                interaction, "Team moderators can't delete server moderators' messages."
            )
        channel: Any = interaction.channel  # a team text channel: authorize() checked
        await interaction.response.defer(ephemeral=True)

        def check(m: Any) -> bool:
            if member is not None and m.author.id != member.id:
                return False
            # team moderators can't delete server moderators' messages
            return privileged or not (
                isinstance(m.author, discord.Member) and is_server_mod(m.author, config)
            )

        deleted = await channel.purge(limit=count, check=check, reason=REASON)
        whose = f" by {member.mention}" if member else ""
        await log_action(
            interaction.guild,
            f"[{team.name}] {interaction.user.mention} purged {len(deleted)} messages{whose} "
            f"in {channel.mention}.",
        )
        await interaction.followup.send(f"Deleted {len(deleted)} messages.", ephemeral=True)

    @tasks.loop(minutes=1)
    @survive
    async def expire_mutes(self) -> None:
        guild = main_guild(self.bot)
        if guild is None:
            return
        for mute in due_mutes(await store.all_mutes(self.bot.db), datetime.now(UTC)):
            try:
                await lift_mute(self.bot, guild, mute)
            except Exception:
                log.exception("lifting team mute %s failed; will retry", mute)

    @expire_mutes.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Vezina) -> None:
    await bot.add_cog(TeamActions(bot))
