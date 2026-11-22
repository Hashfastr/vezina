"""/teamgif: team moderators propose event GIFs; server moderators approve.

`/teamgif set` (run inside a team category) posts the proposal to
#mod-approvals with ✅/❌ reactions. Only server moderators' reactions count:
others are removed. ✅ stores the GIF in team_gifs (used by the live game
posts via games.events.latest_gif); ❌ discards it. A newer proposal for the
same team and event supersedes the pending one. Each proposal is resolved at
most once (store.resolve only moves pending rows).
Rules live in vezina.teamgifs.rules; persistence in vezina.teamgifs.store.
"""

from __future__ import annotations

import logging
import secrets
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from vezina import names, permissions
from vezina.games.events import DEFAULT_GIFS, GIF_EVENT_KEYS, latest_gif
from vezina.nhl.teams import BY_ABBREV, Team
from vezina.services import gifs
from vezina.teamgifs import rehost, rules, store
from vezina.teammods.store import is_team_mod, team_for_channel

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
NO_MENTIONS = discord.AllowedMentions.none()
USER_AGENT = "Vezina Discord bot"
EVENT_CHOICES = [app_commands.Choice(name=rules.event_label(k), value=k) for k in GIF_EVENT_KEYS]
OUTCOMES = {  # status -> (embed field label, colour)
    rules.APPROVED: ("Approved by", discord.Colour.green()),
    rules.DENIED: ("Denied by", discord.Colour.red()),
    rules.SUPERSEDED: ("Superseded by", discord.Colour.light_grey()),
}


is_server_mod = permissions.is_server_mod


def proposal_embed(team: Team, proposal: store.Proposal, current: str) -> discord.Embed:
    event = rules.event_label(proposal.event)
    embed = discord.Embed(title=f"GIF proposal: {team.name} · {event}", colour=team.color)
    embed.add_field(name="Proposed by", value=f"<@{proposal.proposer_id}>")
    embed.add_field(name="Current", value=gifs.label(current), inline=False)
    embed.add_field(name="Proposed", value=proposal.url, inline=False)
    embed.add_field(
        name="Moderators",
        value=f"React {rules.APPROVE_EMOJI} to approve or {rules.DENY_EMOJI} to deny.",
        inline=False,
    )
    embed.set_image(url=proposal.url)
    return embed.set_footer(text=f"Proposal #{proposal.id}")


def outcome_embed(message: Any, status: str, by: str) -> discord.Embed:
    """The original proposal embed, recoloured and stamped with the outcome."""
    label, colour = OUTCOMES[status]
    embeds = getattr(message, "embeds", None) or []
    embed = embeds[0].copy() if embeds else discord.Embed(title="GIF proposal")
    embed.colour = colour
    return embed.add_field(name=label, value=by, inline=False)


def gif_status(approved: dict[str, str], key: str) -> str:
    """What /teamgif show prints for one event."""
    if key in approved:
        return approved[key]
    if key in DEFAULT_GIFS:
        return f"(default: {gifs.label(DEFAULT_GIFS[key])})"
    return "(default placeholder)"


def approvals_channel(guild: Any) -> Any:
    return discord.utils.get(guild.text_channels, name=names.MOD_APPROVALS)


async def stamp_message(channel: Any, message_id: int | None, status: str, by: str) -> None:
    """Best-effort edit of an approval message to show its outcome."""
    if channel is None or message_id is None:
        return
    try:
        message = await channel.fetch_message(message_id)
        await message.edit(embed=outcome_embed(message, status, by), allowed_mentions=NO_MENTIONS)
    except discord.HTTPException:
        log.info("could not update GIF approval message %s", message_id)


async def notify_team(guild: Any, team: Team, text: str) -> None:
    channel = discord.utils.get(guild.text_channels, name=names.team_channel(team, "general"))
    if channel is None:
        return
    try:
        await channel.send(text, allowed_mentions=NO_MENTIONS)
    except discord.HTTPException:
        log.info("could not notify %s about a GIF decision", team.abbrev)


async def rehost_step(bot: Any, guild: Any) -> str | None:
    """/setup step: store local copies of GIFs approved while links were kept
    as-is (before copies were made on approval). A link that can't be fetched
    stays a link and is retried on the next /setup."""
    cog = bot.get_cog("TeamGifs")
    if cog is None or cog.http is None:
        return None
    rows = await bot.db.fetchall("SELECT team, event, url FROM team_gifs")
    copied = failed = 0
    for row in rows:
        if not gifs.is_url(row["url"]):
            continue
        try:
            path = await rehost.download(cog.http, row["url"], f"{row['team']}-{row['event']}")
        except (httpx.HTTPError, TimeoutError, rehost.NotMedia) as exc:
            log.warning("team GIF %s/%s not copied: %s", row["team"], row["event"], exc)
            failed += 1
            continue
        await store.set_team_gif(bot.db, row["team"], row["event"], str(path))
        copied += 1
    if not (copied or failed):
        return None
    return f"Team GIFs copied locally: {copied}" + (f" ({failed} failed)" if failed else "")


class TeamGifs(commands.Cog):
    setup_steps = ((60, rehost_step),)  # run by /setup, see cogs.setup.collect_steps

    group = app_commands.Group(
        name="teamgif", description="Team GIFs for live game posts", guild_only=True
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.http: httpx.AsyncClient | None = None

    async def cog_load(self) -> None:
        self.http = httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=15.0)

    @property
    def client(self) -> httpx.AsyncClient:
        """The HTTP client opened by cog_load."""
        if self.http is None:
            raise RuntimeError("TeamGifs cog is not loaded")
        return self.http

    async def cog_unload(self) -> None:
        if self.http is not None:
            await self.http.aclose()

    async def reply(self, interaction: discord.Interaction, text: str) -> None:
        await interaction.response.send_message(text, ephemeral=True)

    async def channel_team(self, interaction: discord.Interaction) -> Team | None:
        """The team whose category the command ran in; replies with an error if none."""
        team = await team_for_channel(interaction.channel)
        if team is None:
            await self.reply(interaction, "Run this inside a team's category.")
        return team

    @group.command(name="set", description="Propose a new GIF for a game event (team moderators)")
    @app_commands.describe(event="Which game event", url="https link to the GIF")
    @app_commands.choices(event=EVENT_CHOICES)
    async def set_gif(
        self, interaction: discord.Interaction, event: app_commands.Choice[str], url: str
    ) -> None:
        db, user = self.bot.db, interaction.user
        team = await self.channel_team(interaction)
        if team is None:
            return
        if not is_server_mod(user, self.bot.config) and not await is_team_mod(
            db, user.id, team.abbrev
        ):
            return await self.reply(interaction, f"Only {team.name} moderators can propose GIFs.")
        url = url.strip()
        if error := rules.validate_gif_url(url):
            return await self.reply(interaction, error)
        channel = approvals_channel(interaction.guild)
        if channel is None:
            return await self.reply(interaction, "GIF approvals aren't set up yet.")
        proposal_id = await store.create_proposal(db, team.abbrev, event.value, url, user.id)
        proposal = await store.get_proposal(db, proposal_id)
        assert proposal is not None  # just created
        current = await latest_gif(
            db, team.abbrev, event.value, self.bot.config.games.placeholder_gif
        )
        try:
            message = await channel.send(
                embed=proposal_embed(team, proposal, current), allowed_mentions=NO_MENTIONS
            )
        except discord.HTTPException:
            log.exception("could not post GIF proposal %s", proposal_id)
            await store.resolve(db, proposal_id, rules.FAILED)
            return await self.reply(interaction, "Something went wrong. Please try again later.")
        await store.set_approval_message(db, proposal_id, message.id)
        await self.supersede(channel, proposal)
        for emoji in (rules.APPROVE_EMOJI, rules.DENY_EMOJI):
            await message.add_reaction(emoji)
        await self.reply(
            interaction, f"Proposal #{proposal_id} sent to the server moderators for approval."
        )

    async def supersede(self, channel: Any, newer: store.Proposal) -> None:
        """Mark older pending proposals for the same team/event superseded by `newer`."""
        for old in await store.pending_for(self.bot.db, newer.team, newer.event, newer.id):
            if await store.resolve(self.bot.db, old.id, rules.SUPERSEDED):
                await stamp_message(
                    channel, old.approval_message_id, rules.SUPERSEDED, f"Proposal #{newer.id}"
                )

    @group.command(name="show", description="Show this team's current GIFs")
    @app_commands.describe(event="Only this event")
    @app_commands.choices(event=EVENT_CHOICES)
    async def show(
        self, interaction: discord.Interaction, event: app_commands.Choice[str] | None = None
    ) -> None:
        team = await self.channel_team(interaction)
        if team is None:
            return
        approved = await store.team_gifs(self.bot.db, team.abbrev)
        keys = [event.value] if event else list(GIF_EVENT_KEYS)
        lines = [f"**{rules.event_label(k)}**: {gif_status(approved, k)}" for k in keys]
        await self.reply(interaction, f"{team.name} GIFs:\n" + "\n".join(lines))

    @group.command(name="reset", description="Reset a team GIF to the default (server moderators)")
    @app_commands.describe(event="Which game event")
    @app_commands.choices(event=EVENT_CHOICES)
    async def reset(
        self, interaction: discord.Interaction, event: app_commands.Choice[str]
    ) -> None:
        if not is_server_mod(interaction.user, self.bot.config):
            return await self.reply(interaction, "Only server moderators can do that.")
        team = await self.channel_team(interaction)
        if team is None:
            return
        label = rules.event_label(event.value)
        if not await store.delete_team_gif(self.bot.db, team.abbrev, event.value):
            return await self.reply(
                interaction, f"{team.name} already uses the default {label} GIF."
            )
        await self.reply(interaction, f"{team.name} {label} GIF reset to the default.")

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self.handle_reaction(payload)

    async def handle_reaction(self, payload: Any) -> None:
        if self.bot.user is None or payload.guild_id is None or payload.user_id == self.bot.user.id:
            return
        proposal = await store.proposal_for_message(self.bot.db, payload.message_id)
        guild = self.bot.get_guild(payload.guild_id)
        if proposal is None or guild is None:
            return
        member = payload.member or guild.get_member(payload.user_id)
        if member is None or member.bot:
            return
        # the approvals text channel; passed on to the Any-typed helpers below
        channel: Any = self.bot.get_channel(payload.channel_id)
        status = rules.decision_for(str(payload.emoji))
        if status is None or not is_server_mod(member, self.bot.config):
            return await self.remove_reaction(channel, payload, member)
        if proposal.status != rules.PENDING:
            return  # already handled: don't download (or touch the stored copy) again
        copy = None
        stem = f"{proposal.team}-{proposal.event}-{proposal.id}"
        if status == rules.APPROVED:
            # store our own copy: the host can't swap the file after approval. It is
            # saved under a unique temporary name and only renamed into place once
            # this reaction has won the resolve, so a concurrent reaction can't
            # overwrite (or delete) the file team_gifs points to.
            try:
                copy = await rehost.download(
                    self.client, proposal.url, f"{stem}.part-{secrets.token_hex(4)}"
                )
            except (httpx.HTTPError, TimeoutError, rehost.NotMedia) as exc:
                log.info("GIF proposal %s not downloadable: %s", proposal.id, exc)
                await self.remove_reaction(channel, payload, member)
                if channel is not None:
                    await channel.send(
                        f"Proposal #{proposal.id} can't be approved: couldn't download "
                        "a GIF/PNG/WebP/MP4 file from that link (a page link isn't enough).",
                        allowed_mentions=NO_MENTIONS,
                    )
                return
        if not await store.resolve(self.bot.db, proposal.id, status):
            if copy is not None:
                copy.unlink(missing_ok=True)  # our temporary file, never a stored one
            return  # already handled
        if copy is not None:
            copy = copy.replace(copy.with_name(f"{stem}{copy.suffix}"))
        team = BY_ABBREV[proposal.team]
        if copy is not None:
            await store.set_team_gif(self.bot.db, proposal.team, proposal.event, str(copy))
        await stamp_message(channel, proposal.approval_message_id, status, member.mention)
        await notify_team(
            guild,
            team,
            f"<@{proposal.proposer_id}> your {rules.event_label(proposal.event)} GIF proposal "
            f"#{proposal.id} was {status} by the server moderators.",
        )

    async def remove_reaction(self, channel: Any, payload: Any, member: Any) -> None:
        if channel is None:
            return
        try:
            await channel.get_partial_message(payload.message_id).remove_reaction(
                payload.emoji, member
            )
        except discord.HTTPException:
            log.info("could not remove reaction on GIF proposal message %s", payload.message_id)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(TeamGifs(bot))
