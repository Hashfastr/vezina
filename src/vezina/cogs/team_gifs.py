"""/teamgif: team moderators propose event GIFs; server moderators approve.

/teamgif (set, reset) shows only to team moderators in their category and to
server moderators; /gifs shows a team's GIFs to everyone. Team moderators are
checked like /team's (teammods.store.may_moderate: a fan-bound one must still
hold the team role). Each member may use set or reset once per
TEAMGIF_COOLDOWN seconds (TeamGifs.cooldown_wait: a refused command doesn't
count; server moderators have no cooldown). A team moderator's reset is a
proposal too (kind RESET, no file): ✅ puts the default back.

`/teamgif set` (run inside a team category) takes the GIF as an uploaded file
or a direct link to one (GIF pages such as klipy.com/gifs/... are refused),
reads it right away, checks the whole file decodes (vezina.teamgifs.convert)
and converts MP4/WebP to GIF, so live posts can show it as the embed image. It
posts the proposal to #mod-approvals with that file attached and ✅/❌
reactions: moderators judge the attached bytes, and ✅ stores exactly those
(see vezina.teamgifs.rehost), whatever the link serves later. Only server
moderators' reactions count: others are removed. ✅ stores the copy in
team_gifs (used by the live game posts via games.events.latest_gif) and
deletes the copy it replaced; ❌ discards it. A newer proposal for the
same team and event supersedes the older pending ones. Each proposal is
resolved at most once (store.resolve only moves pending rows).

team_gifs.reviewed marks GIFs whose exact stored bytes moderators approved.
GIFs from before that (links copied by /setup's rehost_step, or files the bot
downloaded itself at approval time) are re-reviewed: review_step posts each to
#mod-approvals as a REVIEW proposal with the stored bytes attached and kept as
its pending file. ✅ stores exactly those bytes as reviewed; ❌ resets the GIF
to the default. A team's own proposals don't supersede a re-review; if the GIF
changed meanwhile (a newer approval, a reset), the decision leaves it alone and
the next /setup closes the stale review. Proposals pending from before bytes
were kept have no file: they can only be denied and re-proposed. A proposal
whose approval message is deleted (alone or in a bulk delete) can't be decided
any more: it is FAILED.

Conversions run one at a time (TeamGifs.converting) and file I/O runs in a
thread, so a big upload can't stall the bot. A proposal takes that slot before
it downloads or reads its file, so proposals waiting their turn hold no bytes.
TeamGifs.files keeps the /setup sweep of stale pending files from deleting a
file an approval is moving.
Rules live in vezina.teamgifs.rules; persistence in vezina.teamgifs.store.
"""

from __future__ import annotations

import asyncio
import io
import logging
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from vezina import names
from vezina.feeds.safe_http import USER_AGENT
from vezina.games.events import DEFAULT_GIFS, GIF_EVENT_KEYS, latest_gif
from vezina.nhl.teams import BY_ABBREV, Team
from vezina.permissions import TEAM_MODERATOR, is_server_mod
from vezina.services import gifs
from vezina.services.cooldowns import Cooldown, wait_text
from vezina.services.guild import approvals_channel, live_text_channel
from vezina.services.replies import reply
from vezina.services.text import NO_PINGS
from vezina.teamgifs import convert, rehost, rules, store
from vezina.teammods.store import may_moderate, team_for_channel

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
NOT_DOWNLOADABLE = "Couldn't download that link. Check it opens the file itself, or upload it."
ONE_SOURCE = "Give the GIF either as a link or as an uploaded file (one of them)."
MEDIA_KINDS = "Use a .gif, .mp4, .webp or .png file."
# per member, for set and reset each: a proposal downloads and converts up to
# 25 MB and posts to #mod-approvals
TEAMGIF_COOLDOWN = 60.0
EVENT_CHOICES = [app_commands.Choice(name=rules.event_label(k), value=k) for k in GIF_EVENT_KEYS]
CONVERTED = (".mp4", ".webp")  # stored copies from before conversion existed
OUTCOMES = {  # status -> (embed field label, colour)
    rules.APPROVED: ("Approved by", discord.Colour.green()),
    rules.DENIED: ("Denied by", discord.Colour.red()),
    rules.SUPERSEDED: ("Superseded by", discord.Colour.light_grey()),
}


def proposal_embed(
    team: Team, proposal: store.Proposal, current: str, filename: str
) -> discord.Embed:
    """The approval embed; the downloaded file `filename` is attached to the
    same message and shown in the embed."""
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
    embed.set_image(url=f"attachment://{filename}")  # always a GIF or PNG (convert)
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


def review_embed(team: Team, proposal: store.Proposal, filename: str) -> discord.Embed:
    """The approval embed asking moderators to re-review a stored GIF."""
    event = rules.event_label(proposal.event)
    embed = discord.Embed(title=f"GIF re-review: {team.name} · {event}", colour=team.color)
    embed.add_field(
        name="Why",
        value="This GIF was copied from a link that was approved by its preview, so the "
        "copy itself was never reviewed (the host could have served something else).",
        inline=False,
    )
    embed.add_field(
        name="Moderators",
        value=f"Review the attached file `{filename}`. React {rules.APPROVE_EMOJI} to keep "
        f"exactly that file or {rules.DENY_EMOJI} to reset the GIF to the default.",
        inline=False,
    )
    embed.set_image(url=f"attachment://{filename}")
    return embed.set_footer(text=f"Proposal #{proposal.id}")


def outcome_embed(message: Any, status: str, by: str) -> discord.Embed:
    """The original proposal embed, recoloured and stamped with the outcome."""
    label, colour = OUTCOMES[status]
    embeds = getattr(message, "embeds", None) or []
    embed = embeds[0].copy() if embeds else discord.Embed(title="GIF proposal")
    embed.colour = colour
    return embed.add_field(name=label, value=by, inline=False)


def gif_status(approved: dict[str, str], key: str) -> str:
    """What /gifs prints for one event (stored copies by name, never their path)."""
    if key in approved:
        return gifs.label(approved[key])
    return f"(default: {gifs.label(DEFAULT_GIFS[key])})"


async def stamp_message(channel: Any, message_id: int | None, status: str, by: str) -> None:
    """Best-effort edit of an approval message to show its outcome."""
    if channel is None or message_id is None:
        return
    try:
        message = await channel.fetch_message(message_id)
        await message.edit(embed=outcome_embed(message, status, by), allowed_mentions=NO_PINGS)
    except discord.HTTPException:
        log.info("could not update GIF approval message %s", message_id)


async def tell(channel: Any, text: str) -> None:
    """Best-effort note in #mod-approvals."""
    if channel is None:
        return
    try:
        await channel.send(text, allowed_mentions=NO_PINGS)
    except discord.HTTPException:
        log.info("could not post a GIF approvals note")


async def notify_team(guild: Any, team: Team, text: str) -> None:
    channel = live_text_channel(guild, names.team_channel(team, "general"))
    if channel is None:
        return
    try:
        await channel.send(text, allowed_mentions=NO_PINGS)
    except discord.HTTPException:
        log.info("could not notify %s about a GIF decision", team.abbrev)


async def add_decision_reactions(message: Any, proposal_id: int) -> None:
    """Best-effort ✅/❌ on a posted approval message: it is posted either way,
    and moderators can still react by hand if this fails."""
    try:
        for emoji in (rules.APPROVE_EMOJI, rules.DENY_EMOJI):
            await message.add_reaction(emoji)
    except discord.HTTPException as exc:
        log.info("could not add reactions to GIF proposal #%s: %s", proposal_id, exc)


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
    """/setup step: make every stored team GIF a verified local file that an
    embed shows. Links (approved before copies were made) are downloaded,
    MP4/WebP copies (approved before conversion) are converted to GIF, and GIF
    page links (which never showed) are reset to the default. A GIF that can't
    be fixed is left as it is and retried on the next /setup. Also clears
    stale pending files."""
    cog = bot.get_cog("TeamGifs")
    if cog is None or cog.http is None:
        return None
    async with cog.files:  # not while an approval moves its pending file
        await sweep_pending(bot.db)
    fixed = reset = failed = 0
    for team, event, gif in await store.all_team_gifs(bot.db):
        if gifs.is_url(gif) and rules.is_gif_page(gif):
            await store.delete_team_gif(bot.db, team, event)
            reset += 1
            continue
        try:
            if gifs.is_url(gif):
                data, ext = await rehost.fetch(cog.http, gif)
                stem = f"{team}-{event}"
            elif Path(gif).suffix.lower() in CONVERTED and Path(gif).is_file():
                data = await asyncio.to_thread(Path(gif).read_bytes)
                ext = rehost.media_extension(data) or Path(gif).suffix.lower()
                stem = Path(gif).stem
            else:
                continue
            data, ext = await cog.postable(data, ext)
        except (httpx.HTTPError, TimeoutError, OSError, rehost.NotMedia) as exc:
            log.warning("team GIF %s/%s not fixed: %s", team, event, exc)
            failed += 1
            continue
        path = str(await asyncio.to_thread(rehost.save_stored, stem, data, ext))
        if not await store.replace_team_gif(bot.db, team, event, gif, path):
            await drop_unused(bot.db, path)  # approved or reset meanwhile: keep that
            continue
        await drop_unused(bot.db, gif, keep=path)
        fixed += 1
    parts = [f"{fixed} made postable"] if fixed else []
    if reset:
        parts.append(f"{reset} GIF page link{'s' if reset > 1 else ''} reset to the default")
    if failed:
        parts.append(f"{failed} failed")
    return f"Team GIFs: {', '.join(parts)}." if parts else None


async def close_stale_reviews(db: Any, channel: Any) -> set[tuple[str, str, str]]:
    """Close re-reviews that can't be decided any more: never posted (no
    approval message: a crash or failure mid-post) or about a GIF no longer in
    use. Returns (team, event, url) of the ones still open."""
    current = {(t, e): url for t, e, url in await store.all_team_gifs(db)}
    still_open = set()
    for review in await store.pending_reviews(db):
        if review.approval_message_id is None:
            status = rules.FAILED
        elif current.get((review.team, review.event)) != review.url:
            status = rules.SUPERSEDED
        else:
            still_open.add((review.team, review.event, review.url))
            continue
        if await store.resolve(db, review.id, status):
            rehost.discard_pending(review.id)
            if status == rules.SUPERSEDED:
                await stamp_message(
                    channel, review.approval_message_id, status, "a newer GIF (or a reset)"
                )
    return still_open


async def review_step(bot: Any, guild: Any) -> str | None:
    """/setup step (after rehost_step): post every stored GIF not reviewed as
    bytes to #mod-approvals, with those bytes kept as the proposal's pending
    file (what ✅ stores). One open re-review per GIF. Links are left to
    rehost_step (a link it couldn't copy is retried there)."""
    cog = bot.get_cog("TeamGifs")
    if cog is None:
        return None
    db = bot.db
    channel = approvals_channel(guild)
    open_reviews = await close_stale_reviews(db, channel)
    todo = [
        row
        for row in await store.unreviewed_gifs(db)
        if row not in open_reviews and rehost.is_stored(row[2])
    ]
    if not todo:
        return None
    if channel is None:
        return f"Team GIFs: {len(todo)} need a re-review, but #{names.MOD_APPROVALS} is missing."
    proposer = bot.user.id if bot.user is not None else 0
    posted = failed = 0
    for team_abbrev, event, gif in todo:
        team = BY_ABBREV.get(team_abbrev)
        if team is None:
            continue
        proposal_id = await store.create_proposal(
            db, team_abbrev, event, gif, proposer, kind=rules.REVIEW
        )
        proposal = await store.get_proposal(db, proposal_id)
        assert proposal is not None  # just created
        ext = Path(gif).suffix.lower()
        filename = f"review-{proposal_id}{ext}"
        try:
            data = await asyncio.to_thread(Path(gif).read_bytes)
            await asyncio.to_thread(rehost.save_pending, proposal_id, data, ext)
            message = await channel.send(
                embed=review_embed(team, proposal, filename),
                file=discord.File(io.BytesIO(data), filename=filename),
                allowed_mentions=NO_PINGS,
            )
        except (OSError, discord.HTTPException) as exc:
            log.warning("could not post re-review of %s/%s: %s", team_abbrev, event, exc)
            if await store.resolve(db, proposal_id, rules.FAILED):
                rehost.discard_pending(proposal_id)
            failed += 1
            continue
        await store.set_approval_message(db, proposal_id, message.id)
        posted += 1
        await add_decision_reactions(message, proposal_id)
    parts = [f"{posted} sent to #{names.MOD_APPROVALS} for a re-review"] if posted else []
    if failed:
        parts.append(f"{failed} re-review{'s' if failed > 1 else ''} not posted")
    return f"Team GIFs: {', '.join(parts)}." if parts else None


class TeamGifs(commands.Cog):
    # run by /setup, see cogs.setup.collect_steps
    setup_steps = ((60, rehost_step), (61, review_step))

    group = app_commands.Group(
        name="teamgif",
        description="Team GIFs for live game posts (team moderators)",
        guild_only=True,
        default_permissions=TEAM_MODERATOR,
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.http: httpx.AsyncClient | None = None
        self.converting = asyncio.Semaphore(1)  # one conversion at a time (CPU, memory)
        self.files = asyncio.Lock()  # approvals moving pending files vs the /setup sweep
        self.cooldown = Cooldown(timedelta(seconds=TEAMGIF_COOLDOWN))  # set and reset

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

    async def postable(self, data: bytes, ext: str) -> tuple[bytes, str]:
        """convert.to_postable in a thread, one file at a time."""
        async with self.converting:
            return await asyncio.to_thread(convert.to_postable, data, ext)

    def cooldown_wait(self, user: Any) -> str | None:
        """What to tell `user` if they used set or reset less than
        TEAMGIF_COOLDOWN ago, else None (and this use counts). Server
        moderators have no cooldown. Called past the refusals: a refused
        command doesn't spend it."""
        if is_server_mod(user, self.bot.config):
            return None
        wait = self.cooldown.wait(user.id, discord.utils.utcnow())
        return None if wait is None else wait_text(wait.total_seconds())

    async def channel_team(self, interaction: discord.Interaction) -> Team | None:
        """The team whose category the command ran in; replies with an error if none."""
        team = team_for_channel(interaction.channel)
        if team is None:
            await reply(interaction, "Run this inside a team's category.")
        return team

    @group.command(name="set", description="Propose a new GIF for a game event (team moderators)")
    @app_commands.describe(
        event="Which game event",
        link="Direct https link to a .gif, .mp4, .webp or .png file",
        file="Or upload the file (.gif, .mp4, .webp or .png)",
    )
    @app_commands.choices(event=EVENT_CHOICES)
    async def set_gif(
        self,
        interaction: discord.Interaction,
        event: app_commands.Choice[str],
        link: str | None = None,
        file: discord.Attachment | None = None,
    ) -> None:
        db, user = self.bot.db, interaction.user
        team = await self.channel_team(interaction)
        if team is None:
            return
        if not is_server_mod(user, self.bot.config) and not await may_moderate(db, user, team):
            return await reply(interaction, f"Only {team.name} moderators can propose GIFs.")
        link = (link or "").strip() or None
        if (link is None) == (file is None):
            return await reply(interaction, ONE_SOURCE)
        if link is not None and (error := rules.validate_gif_url(link)):
            return await reply(interaction, error)
        if file is not None and file.size > rehost.MAX_INPUT_BYTES:  # never read
            too_big = "That isn't a usable GIF: the file is larger than 25 MB."
            return await reply(interaction, f"{too_big} {MEDIA_KINDS}")
        channel = approvals_channel(interaction.guild)
        if channel is None:
            return await reply(interaction, "GIF approvals aren't set up yet.")
        if wait := self.cooldown_wait(user):
            return await reply(interaction, wait)
        await interaction.response.defer(ephemeral=True, thinking=True)
        # read it now: moderators review these bytes and approval stores them
        try:
            data, ext = await self.load_media(link, file)
        except rehost.NotMedia as exc:
            log.info("GIF proposal refused: %s", exc)
            return await reply(interaction, f"That isn't a usable GIF: {exc}. {MEDIA_KINDS}")
        except (httpx.HTTPError, TimeoutError, discord.HTTPException) as exc:
            log.info("GIF proposal %s not downloadable: %s", link or "upload", exc)
            return await reply(interaction, NOT_DOWNLOADABLE)
        source = link if link is not None else f"Uploaded file: {file.filename if file else ''}"
        proposal_id = await store.create_proposal(db, team.abbrev, event.value, source, user.id)
        proposal = await store.get_proposal(db, proposal_id)
        assert proposal is not None  # just created
        current = await latest_gif(db, team.abbrev, event.value)
        filename = f"proposal-{proposal_id}{ext}"
        try:
            await asyncio.to_thread(rehost.save_pending, proposal_id, data, ext)
            message = await channel.send(
                embed=proposal_embed(team, proposal, current, filename),
                file=discord.File(io.BytesIO(data), filename=filename),
                allowed_mentions=NO_PINGS,
            )
        except (OSError, discord.HTTPException):
            log.exception("could not post GIF proposal %s", proposal_id)
            await store.resolve(db, proposal_id, rules.FAILED)
            rehost.discard_pending(proposal_id)
            return await reply(interaction, "Something went wrong. Please try again later.")
        await store.set_approval_message(db, proposal_id, message.id)
        await self.supersede(channel, proposal)
        await add_decision_reactions(message, proposal_id)
        await reply(interaction, "Proposal sent to the server moderators for approval.")

    async def load_media(
        self, link: str | None, file: discord.Attachment | None
    ) -> tuple[bytes, str]:
        """The proposed GIF, verified and made postable (convert.to_postable).
        Downloads or reads it only once it has the conversion slot: proposals
        waiting their turn hold no bytes (set_gif refuses an upload over 25 MB
        first). Raises NotMedia, or httpx/Discord errors when it can't be
        fetched."""
        async with self.converting:
            if file is not None:
                data = await file.read()
                ext = rehost.media_extension(data)
                if ext is None:
                    raise rehost.NotMedia("it isn't a GIF, MP4, WebP or PNG file")
            else:
                assert link is not None  # set_gif checks one is given
                data, ext = await rehost.fetch(self.client, link)
            return await asyncio.to_thread(convert.to_postable, data, ext)

    async def supersede(self, channel: Any, newer: store.Proposal) -> None:
        """Mark older pending proposals for the same team/event superseded by `newer`
        (only older: of two proposals made at once, the newer one stays)."""
        for old in await store.pending_before(self.bot.db, newer.team, newer.event, newer.id):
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
        await reply(interaction, f"{team.name} GIFs:\n" + "\n".join(lines))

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
        if not server_mod and not await may_moderate(db, user, team):
            return await reply(interaction, f"Only {team.name} moderators can reset GIFs.")
        label = rules.event_label(event.value)
        if event.value not in await store.team_gifs(db, team.abbrev):
            return await reply(interaction, f"{team.name} already uses the default {label} GIF.")
        channel = approvals_channel(interaction.guild)
        if not server_mod and channel is None:  # a team moderator's reset is a proposal
            return await reply(interaction, "GIF approvals aren't set up yet.")
        if wait := self.cooldown_wait(user):
            return await reply(interaction, wait)
        if not server_mod:
            return await self.propose_reset(interaction, team, event.value, channel)
        previous = await store.delete_team_gif(db, team.abbrev, event.value)
        if previous is None:  # a concurrent reset won
            return await reply(interaction, f"{team.name} already uses the default {label} GIF.")
        await drop_unused(db, previous)
        await reply(interaction, f"{team.name} {label} GIF reset to the default.")

    async def propose_reset(
        self, interaction: discord.Interaction, team: Team, event: str, channel: Any
    ) -> None:
        """Post a reset request to #mod-approvals (`channel`) for a server
        moderator's ✅."""
        db = self.bot.db
        proposal_id = await store.create_proposal(
            db, team.abbrev, event, "", interaction.user.id, kind=rules.RESET
        )
        proposal = await store.get_proposal(db, proposal_id)
        assert proposal is not None  # just created
        current = await latest_gif(db, team.abbrev, event)
        try:
            message = await channel.send(
                embed=reset_embed(team, proposal, current), allowed_mentions=NO_PINGS
            )
        except discord.HTTPException:
            log.exception("could not post GIF reset request %s", proposal_id)
            await store.resolve(db, proposal_id, rules.FAILED)
            return await reply(interaction, "Something went wrong. Please try again later.")
        await store.set_approval_message(db, proposal_id, message.id)
        await self.supersede(channel, proposal)
        await add_decision_reactions(message, proposal_id)
        await reply(interaction, "Reset request sent to the server moderators for approval.")

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self.approval_message_deleted(payload.message_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        for message_id in payload.message_ids:
            await self.approval_message_deleted(message_id)

    async def approval_message_deleted(self, message_id: int) -> None:
        """A pending proposal whose approval message was deleted can never be
        decided: close it (FAILED) so it holds no file and, for a re-review,
        the next /setup asks again."""
        proposal = await store.proposal_for_message(self.bot.db, message_id)
        if proposal is None or proposal.status != rules.PENDING:
            return
        if await store.resolve(self.bot.db, proposal.id, rules.FAILED):
            rehost.discard_pending(proposal.id)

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
        if status == rules.APPROVED and proposal.kind != rules.RESET:
            return await self.approve(channel, payload, member, guild, proposal)
        if not await store.resolve(self.bot.db, proposal.id, status):
            return  # already handled
        if proposal.kind == rules.RESET:
            if status == rules.APPROVED:
                previous = await store.delete_team_gif(self.bot.db, proposal.team, proposal.event)
                await drop_unused(self.bot.db, previous)
        else:
            rehost.discard_pending(proposal.id)
        if proposal.kind == rules.REVIEW and not await store.delete_team_gif_if(
            self.bot.db, proposal.team, proposal.event, proposal.url
        ):
            # the GIF changed since the re-review was posted: leave the new one
            await stamp_message(channel, proposal.approval_message_id, status, member.mention)
            return await tell(
                channel, f"Proposal #{proposal.id}: that GIF was already replaced; nothing reset."
            )
        if proposal.kind == rules.REVIEW:
            await drop_unused(self.bot.db, proposal.url)
        await self.announce(channel, guild, proposal, status, member)

    async def approve(
        self, channel: Any, payload: Any, member: Any, guild: Any, proposal: store.Proposal
    ) -> None:
        """✅ on a GIF proposal: store the bytes downloaded at proposal time (the
        file attached to the approval message)."""
        stored: str | None = None
        async with self.files:  # the /setup sweep must not delete it meanwhile
            pending = rehost.pending_file(proposal.id)
            if pending is not None:
                if not await store.resolve(self.bot.db, proposal.id, rules.APPROVED):
                    return  # already handled: the pending file belongs to the winner
                try:
                    # unique per proposal, so this never overwrites another stored copy
                    stem = f"{proposal.team}-{proposal.event}-{proposal.id}"
                    stored = str(rehost.promote(pending, stem))
                except OSError:
                    log.warning("approved GIF proposal %s lost its file", proposal.id)
        if pending is None:
            fresh = await store.get_proposal(self.bot.db, proposal.id)
            if fresh is None or fresh.status != rules.PENDING:
                return  # a concurrent reaction decided it (and moved the file)
            await self.remove_reaction(channel, payload, member)
            return await tell(
                channel,
                f"Proposal #{proposal.id} can't be approved: its downloaded file is "
                "missing. Deny it and propose the GIF again.",
            )
        if stored is None:  # resolved, but the file went before it could be moved
            return await tell(
                channel,
                f"Proposal #{proposal.id} was approved, but its downloaded file is gone, so "
                "nothing was stored. Ask the team to propose the GIF again.",
            )
        if proposal.kind == rules.REVIEW:
            # keep the reviewed copy only if the GIF is still the one reviewed
            db = self.bot.db
            if not await store.replace_team_gif(
                db, proposal.team, proposal.event, proposal.url, stored, reviewed=True
            ):
                await drop_unused(db, stored)
                await stamp_message(
                    channel, proposal.approval_message_id, rules.APPROVED, member.mention
                )
                return await tell(
                    channel, f"Proposal #{proposal.id}: that GIF was already replaced; kept that."
                )
            previous: str | None = proposal.url
        else:
            previous = await store.set_team_gif(self.bot.db, proposal.team, proposal.event, stored)
        await drop_unused(self.bot.db, previous, keep=stored)
        await self.announce(channel, guild, proposal, rules.APPROVED, member)

    async def announce(
        self, channel: Any, guild: Any, proposal: store.Proposal, status: str, member: Any
    ) -> None:
        """Stamp the approval message and tell the team how it was decided."""
        await stamp_message(channel, proposal.approval_message_id, status, member.mention)
        if proposal.kind == rules.REVIEW:  # no proposer: the bot asked
            if status == rules.DENIED:
                await notify_team(
                    guild,
                    BY_ABBREV[proposal.team],
                    f"The {rules.event_label(proposal.event)} GIF was reset to the default "
                    "after a moderator review.",
                )
            return
        await notify_team(
            guild,
            BY_ABBREV[proposal.team],
            f"<@{proposal.proposer_id}> your {rules.event_label(proposal.event)} GIF "
            f"{'reset request' if proposal.kind == rules.RESET else 'proposal'} "
            f"was {status} by the server moderators.",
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
