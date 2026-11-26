"""/teamgif: team moderators propose event GIFs; server moderators approve.

/teamgif (set, reset) shows only to team moderators in their category and to
server moderators; /gifs shows a team's GIFs to everyone. A team moderator's
reset is a proposal too (kind RESET, no file): ✅ puts the default back.

`/teamgif set` (run inside a team category) downloads the GIF right away and
posts the proposal to #mod-approvals with that file attached and ✅/❌
reactions: moderators judge the attached bytes, and ✅ stores exactly those
(see vezina.teamgifs.rehost), whatever the link serves later. Only server
moderators' reactions count: others are removed. ✅ stores the copy in
team_gifs (used by the live game posts via games.events.latest_gif) and
deletes the copy it replaced; ❌ discards it. A newer proposal for the
same team and event supersedes the pending one. Each proposal is resolved at
most once (store.resolve only moves pending rows).
Rules live in vezina.teamgifs.rules; persistence in vezina.teamgifs.store.
"""

from __future__ import annotations

import asyncio
import io
import logging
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
UNFURL_TRIES, UNFURL_DELAY = 10, 1.0  # wait up to ~10 s for Discord's link preview
NOT_DOWNLOADABLE = (
    "Couldn't download a GIF/PNG/WebP/MP4 file from that link (a page link isn't enough)."
)
EVENT_CHOICES = [app_commands.Choice(name=rules.event_label(k), value=k) for k in GIF_EVENT_KEYS]
OUTCOMES = {  # status -> (embed field label, colour)
    rules.APPROVED: ("Approved by", discord.Colour.green()),
    rules.DENIED: ("Denied by", discord.Colour.red()),
    rules.SUPERSEDED: ("Superseded by", discord.Colour.light_grey()),
}


is_server_mod = permissions.is_server_mod


def proposal_embed(
    team: Team, proposal: store.Proposal, current: str, filename: str
) -> discord.Embed:
    """The approval embed; the downloaded file `filename` is attached to the
    same message (shown in the embed unless it is a video)."""
    event = rules.event_label(proposal.event)
    embed = discord.Embed(title=f"GIF proposal: {team.name} · {event}", colour=team.color)
    embed.add_field(name="Proposed by", value=f"<@{proposal.proposer_id}>")
    embed.add_field(name="Current", value=gifs.label(current), inline=False)
    embed.add_field(name="Proposed", value=proposal.url, inline=False)
    embed.add_field(
        name="Moderators",
        value=f"Review the attached file `{filename}`: approving stores exactly that file, "
        "not whatever the link shows later. "
        f"React {rules.APPROVE_EMOJI} to approve or {rules.DENY_EMOJI} to deny.",
        inline=False,
    )
    if not filename.endswith(".mp4"):  # a video plays as the attachment itself
        embed.set_image(url=f"attachment://{filename}")
    return embed.set_footer(text=f"Proposal #{proposal.id}")


def reset_embed(team: Team, proposal: store.Proposal, current: str) -> discord.Embed:
    """The approval embed of a team moderator's request to reset a GIF."""
    event = rules.event_label(proposal.event)
    embed = discord.Embed(title=f"GIF reset: {team.name} · {event}", colour=team.color)
    embed.add_field(name="Requested by", value=f"<@{proposal.proposer_id}>")
    embed.add_field(name="Current", value=gifs.label(current), inline=False)
    embed.add_field(
        name="Moderators",
        value=f"React {rules.APPROVE_EMOJI} to put the default GIF back or "
        f"{rules.DENY_EMOJI} to keep the current one.",
        inline=False,
    )
    return embed.set_footer(text=f"Proposal #{proposal.id}")


def outcome_embed(message: Any, status: str, by: str) -> discord.Embed:
    """The original proposal embed, recoloured and stamped with the outcome."""
    label, colour = OUTCOMES[status]
    embeds = getattr(message, "embeds", None) or []
    embed = embeds[0].copy() if embeds else discord.Embed(title="GIF proposal")
    embed.colour = colour
    return embed.add_field(name=label, value=by, inline=False)


def gif_status(approved: dict[str, str], key: str) -> str:
    """What /gifs prints for one event."""
    if key in approved:
        return approved[key]
    if key in DEFAULT_GIFS:
        return f"(default: {gifs.label(DEFAULT_GIFS[key])})"
    return "(default placeholder)"


def embed_media(embeds: Any) -> list[str]:
    """Animated media in Discord link previews: video then image URLs, each
    also through Discord's proxy. Thumbnails are left out: they're stills."""
    found: list[str] = []
    for embed in embeds or []:
        for part in (embed.video, embed.image):
            for url in (getattr(part, "url", None), getattr(part, "proxy_url", None)):
                if url and url not in found:
                    found.append(url)
    return found


async def unfurl_media(channel: Any, url: str) -> list[str]:
    """Media URLs Discord's preview of `url` shows: post the link in `channel`
    (#mod-approvals), wait up to UNFURL_TRIES x UNFURL_DELAY for Discord to add
    its embed, then delete the message. Discord's crawler gets through the
    bot checks some GIF sites put in front of their pages."""
    try:
        message = await channel.send(url, allowed_mentions=NO_MENTIONS)
    except discord.HTTPException:
        log.info("could not post %s to read its preview", url)
        return []
    try:
        for _ in range(UNFURL_TRIES):
            await asyncio.sleep(UNFURL_DELAY)
            try:
                found = embed_media((await channel.fetch_message(message.id)).embeds)
            except discord.HTTPException:
                return []
            if found:
                return found
        return []
    finally:
        try:
            await message.delete()
        except discord.HTTPException:
            log.info("could not delete the preview message for %s", url)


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


async def drop_unused(db: Any, gif: str | None, keep: str | None = None) -> None:
    """Delete the stored copy `gif` once no team uses it (links are left alone)."""
    if gif and gif != keep and not await store.gif_in_use(db, gif):
        rehost.remove_stored(gif)


async def sweep_pending(db: Any) -> int:
    """Delete pending files whose proposal is no longer pending (left behind by a
    crash, or by proposals decided before this cleanup existed)."""
    directory = rehost.pending_dir()
    if not directory.is_dir():
        return 0
    # list files before reading statuses: a file saved after this listing
    # belongs to a proposal created after it, which the query still sees pending
    files = [p for p in directory.iterdir() if rehost.is_pending_name(p)]
    pending = await store.pending_ids(db)
    stale = [p for p in files if int(p.stem) not in pending]
    for path in stale:
        path.unlink(missing_ok=True)
    return len(stale)


async def rehost_step(bot: Any, guild: Any) -> str | None:
    """/setup step: store local copies of GIFs approved while links were kept
    as-is (before copies were made on approval). A link that can't be fetched
    stays a link and is retried on the next /setup. Also clears stale pending
    files."""
    cog = bot.get_cog("TeamGifs")
    if cog is None or cog.http is None:
        return None
    await sweep_pending(bot.db)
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
        if not await store.replace_team_gif(
            bot.db, row["team"], row["event"], row["url"], str(path)
        ):  # approved or reset meanwhile: keep that decision
            await drop_unused(bot.db, str(path))
            continue
        copied += 1
    if not (copied or failed):
        return None
    return f"Team GIFs copied locally: {copied}" + (f" ({failed} failed)" if failed else "")


class TeamGifs(commands.Cog):
    setup_steps = ((60, rehost_step),)  # run by /setup, see cogs.setup.collect_steps

    group = app_commands.Group(
        name="teamgif",
        description="Team GIFs for live game posts (team moderators)",
        guild_only=True,
        default_permissions=permissions.TEAM_MODERATOR,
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
        if interaction.response.is_done():  # deferred while downloading
            await interaction.followup.send(text, ephemeral=True)
        else:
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
        await interaction.response.defer(ephemeral=True, thinking=True)
        # download now: moderators review these bytes and approval stores them
        try:
            data, ext = await self.fetch_media(channel, url)
        except (httpx.HTTPError, TimeoutError, rehost.NotMedia) as exc:
            log.info("GIF proposal link %s not downloadable: %s", url, exc)
            return await self.reply(interaction, NOT_DOWNLOADABLE)
        proposal_id = await store.create_proposal(db, team.abbrev, event.value, url, user.id)
        proposal = await store.get_proposal(db, proposal_id)
        assert proposal is not None  # just created
        current = await latest_gif(
            db, team.abbrev, event.value, self.bot.config.games.placeholder_gif
        )
        filename = f"proposal-{proposal_id}{ext}"
        try:
            rehost.save_pending(proposal_id, data, ext)
            message = await channel.send(
                embed=proposal_embed(team, proposal, current, filename),
                file=discord.File(io.BytesIO(data), filename=filename),
                allowed_mentions=NO_MENTIONS,
            )
        except (OSError, discord.HTTPException):
            log.exception("could not post GIF proposal %s", proposal_id)
            await store.resolve(db, proposal_id, rules.FAILED)
            rehost.discard_pending(proposal_id)
            return await self.reply(interaction, "Something went wrong. Please try again later.")
        await store.set_approval_message(db, proposal_id, message.id)
        await self.supersede(channel, proposal)
        for emoji in (rules.APPROVE_EMOJI, rules.DENY_EMOJI):
            await message.add_reaction(emoji)
        await self.reply(
            interaction, f"Proposal #{proposal_id} sent to the server moderators for approval."
        )

    async def fetch_media(self, channel: Any, url: str) -> tuple[bytes, str]:
        """Download the GIF a proposal links to. A Klipy/Tenor/Giphy page is
        resolved to its media through Discord's preview of it (`unfurl_media`).
        Raises like rehost.fetch."""
        if not rules.is_gif_page(url):
            return await rehost.fetch(self.client, url)
        error: Exception = rehost.NotMedia("Discord's preview of that link showed no GIF")
        for media in await unfurl_media(channel, url):
            try:
                return await rehost.fetch(self.client, media)
            except (httpx.HTTPError, TimeoutError, rehost.NotMedia) as exc:
                error = exc
        raise error

    async def supersede(self, channel: Any, newer: store.Proposal) -> None:
        """Mark older pending proposals for the same team/event superseded by `newer`."""
        for old in await store.pending_for(self.bot.db, newer.team, newer.event, newer.id):
            if await store.resolve(self.bot.db, old.id, rules.SUPERSEDED):
                rehost.discard_pending(old.id)
                await stamp_message(
                    channel, old.approval_message_id, rules.SUPERSEDED, f"Proposal #{newer.id}"
                )

    @app_commands.command(name="gifs", description="Show this team's current GIFs")
    @app_commands.guild_only()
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

    @group.command(name="reset", description="Reset a team GIF to the default")
    @app_commands.describe(event="Which game event")
    @app_commands.choices(event=EVENT_CHOICES)
    async def reset(
        self, interaction: discord.Interaction, event: app_commands.Choice[str]
    ) -> None:
        """Server moderators reset right away; a team's moderators propose it."""
        db, user = self.bot.db, interaction.user
        team = await self.channel_team(interaction)
        if team is None:
            return
        server_mod = is_server_mod(user, self.bot.config)
        if not server_mod and not await is_team_mod(db, user.id, team.abbrev):
            return await self.reply(interaction, f"Only {team.name} moderators can reset GIFs.")
        label = rules.event_label(event.value)
        if event.value not in await store.team_gifs(db, team.abbrev):
            return await self.reply(
                interaction, f"{team.name} already uses the default {label} GIF."
            )
        if not server_mod:
            return await self.propose_reset(interaction, team, event.value)
        previous = await store.delete_team_gif(db, team.abbrev, event.value)
        if previous is None:  # a concurrent reset won
            return await self.reply(
                interaction, f"{team.name} already uses the default {label} GIF."
            )
        await drop_unused(db, previous)
        await self.reply(interaction, f"{team.name} {label} GIF reset to the default.")

    async def propose_reset(self, interaction: discord.Interaction, team: Team, event: str) -> None:
        """Post a reset request to #mod-approvals for a server moderator's ✅."""
        db = self.bot.db
        channel = approvals_channel(interaction.guild)
        if channel is None:
            return await self.reply(interaction, "GIF approvals aren't set up yet.")
        proposal_id = await store.create_proposal(
            db, team.abbrev, event, "", interaction.user.id, kind=rules.RESET
        )
        proposal = await store.get_proposal(db, proposal_id)
        assert proposal is not None  # just created
        current = await latest_gif(db, team.abbrev, event, self.bot.config.games.placeholder_gif)
        try:
            message = await channel.send(
                embed=reset_embed(team, proposal, current), allowed_mentions=NO_MENTIONS
            )
        except discord.HTTPException:
            log.exception("could not post GIF reset request %s", proposal_id)
            await store.resolve(db, proposal_id, rules.FAILED)
            return await self.reply(interaction, "Something went wrong. Please try again later.")
        await store.set_approval_message(db, proposal_id, message.id)
        await self.supersede(channel, proposal)
        for emoji in (rules.APPROVE_EMOJI, rules.DENY_EMOJI):
            await message.add_reaction(emoji)
        await self.reply(
            interaction, f"Reset request #{proposal_id} sent to the server moderators for approval."
        )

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
        pending = None
        if status == rules.APPROVED and proposal.kind != rules.RESET:
            # the bytes downloaded at proposal time, attached to the approval message
            pending = rehost.pending_file(proposal.id)
            if pending is None:
                fresh = await store.get_proposal(self.bot.db, proposal.id)
                if fresh is None or fresh.status != rules.PENDING:
                    return  # a concurrent reaction decided it (and moved the file)
                await self.remove_reaction(channel, payload, member)
                if channel is not None:
                    await channel.send(
                        f"Proposal #{proposal.id} can't be approved: its downloaded file is "
                        "missing. Deny it and propose the GIF again.",
                        allowed_mentions=NO_MENTIONS,
                    )
                return
        if not await store.resolve(self.bot.db, proposal.id, status):
            return  # already handled: the pending file belongs to the winner
        team = BY_ABBREV[proposal.team]
        if proposal.kind == rules.RESET:
            if status == rules.APPROVED:
                previous = await store.delete_team_gif(self.bot.db, proposal.team, proposal.event)
                await drop_unused(self.bot.db, previous)
        elif pending is not None:
            # unique per proposal, so this never overwrites another stored copy
            stored = str(rehost.promote(pending, f"{proposal.team}-{proposal.event}-{proposal.id}"))
            previous = await store.set_team_gif(self.bot.db, proposal.team, proposal.event, stored)
            await drop_unused(self.bot.db, previous, keep=stored)
        else:
            rehost.discard_pending(proposal.id)
        await stamp_message(channel, proposal.approval_message_id, status, member.mention)
        await notify_team(
            guild,
            team,
            f"<@{proposal.proposer_id}> your {rules.event_label(proposal.event)} GIF "
            f"{'reset request' if proposal.kind == rules.RESET else 'proposal'} "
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
