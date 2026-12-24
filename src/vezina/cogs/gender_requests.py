"""Gender change requests: /gender-request posts to #mod-approvals, where a
moderator approves or denies it with buttons.

The buttons are DynamicItems whose custom_id carries the request id
(`gender:approve:<id>`), so they keep working after a restart. Every click
re-reads the request from the DB, and set_status only succeeds on a pending
request, so each request is handled exactly once.

A moderator deleting a request's post counts as a denial (the member is told
and the cooldown applies, as for the Deny button). #mod-approvals then gets a
note with an "Approve anyway" button (`gender:overrule:<id>`) so a moderator
can overrule it. A request the bot never managed to post is not a decision,
nor is one whose post /archive set aside with its #mod-approvals: either is
closed as FAILED and the member may ask again straight away (in the live
#mod-approvals; the old post's buttons then say it was already handled).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina import names
from vezina.bot import bot_of
from vezina.cogs.onboarding import GENDER_LABELS, apply_roles
from vezina.exile import store as exile_store
from vezina.onboarding import requests, store
from vezina.onboarding.flow import gender_roles
from vezina.permissions import is_server_mod
from vezina.services.cooldowns import per_member
from vezina.services.defang import defang_links
from vezina.services.guild import live_text_channel
from vezina.services.replies import reply
from vezina.services.text import clip

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)

GENDER_CHOICES = [app_commands.Choice(name=label, value=g) for g, label in GENDER_LABELS.items()]
# approve? -> (label, status, embed colour)
DECISIONS = {
    True: ("Approved", requests.APPROVED, discord.Colour.green()),
    False: ("Denied", requests.DENIED, discord.Colour.red()),
}


# --- Embed and buttons -------------------------------------------------------


FIELD_MAX = 1024  # Discord's limit for an embed field's value


def shown_reason(reason: str | None) -> str:
    """The member's reason as #mod-approvals shows it: posted under the bot's
    name, so its links are defanged (none clickable), and cut to fit a field."""
    return clip(defang_links(reason, code=False), FIELD_MAX) if reason else "(none given)"


def request_embed(
    user: discord.abc.User, current: str, requested: str, reason: str | None
) -> discord.Embed:
    embed = discord.Embed(title="Gender change request", colour=discord.Colour.orange())
    embed.add_field(name="Member", value=f"{user.mention} ({user.id})", inline=False)
    embed.add_field(name="Current", value=GENDER_LABELS[current])
    embed.add_field(name="Requested", value=GENDER_LABELS[requested])
    embed.add_field(name="Reason", value=shown_reason(reason), inline=False)
    return embed


def handled_embed(message: discord.Message | None, approve: bool, moderator: Any) -> discord.Embed:
    """The original request embed, recoloured and stamped with the handler."""
    label, _, colour = DECISIONS[approve]
    embeds = message.embeds if message else []
    embed = embeds[0].copy() if embeds else discord.Embed(title="Gender change request")
    embed.colour = colour
    embed.add_field(name=f"{label} by", value=moderator.mention, inline=False)
    return embed


def deleted_embed(request: requests.GenderRequest) -> discord.Embed:
    """The #mod-approvals note for a request denied by deleting its post."""
    embed = discord.Embed(
        title="Gender change request denied",
        description="Its post was deleted, which counts as a denial. "
        "A moderator can still approve it.",
        colour=discord.Colour.red(),
    )
    embed.add_field(name="Member", value=f"<@{request.user_id}> ({request.user_id})", inline=False)
    embed.add_field(name="Requested", value=GENDER_LABELS[request.requested])
    embed.add_field(name="Reason", value=shown_reason(request.reason), inline=False)
    return embed


def disabled_view(labels: tuple[str, ...] = ("Approve", "Deny")) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for label in labels:
        view.add_item(discord.ui.Button(label=label, disabled=True))
    return view


class DecisionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"gender:(?P<action>approve|deny):(?P<id>\d+)",
):
    def __init__(self, approve: bool, request_id: int) -> None:
        action = "approve" if approve else "deny"
        super().__init__(
            discord.ui.Button(
                label=action.capitalize(),
                style=discord.ButtonStyle.success if approve else discord.ButtonStyle.danger,
                custom_id=f"gender:{action}:{request_id}",
            )
        )
        self.approve, self.request_id = approve, request_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
    ) -> DecisionButton:
        return cls(match["action"] == "approve", int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await handle_decision(interaction, self.request_id, self.approve)


def decision_view(request_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(DecisionButton(True, request_id))
    view.add_item(DecisionButton(False, request_id))
    return view


OVERRULE_LABEL = "Approve anyway"


class OverruleButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"gender:overrule:(?P<id>\d+)",
):
    """Approves a request that was denied by deleting its post."""

    def __init__(self, request_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label=OVERRULE_LABEL,
                style=discord.ButtonStyle.success,
                custom_id=f"gender:overrule:{request_id}",
            )
        )
        self.request_id = request_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
    ) -> OverruleButton:
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await handle_overrule(interaction, self.request_id)


def overrule_view(request_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(OverruleButton(request_id))
    return view


REQUEST_COOLDOWN = timedelta(hours=1)  # between requests (e.g. right after a denial)

# --- Handlers ----------------------------------------------------------------


async def handle_request(
    interaction: discord.Interaction, requested: str, reason: str | None
) -> None:
    bot, user, guild = bot_of(interaction), interaction.user, interaction.guild
    if guild is None:  # guild-only command
        return
    channel = approvals_channel(guild)
    profile = await store.get_profile(bot.db, user.id)
    pending = await requests.pending_for(bot.db, user.id)
    if pending is not None:
        # nobody can approve it any more: without this the member could never ask again
        orphan = await orphan_kind(guild, pending)
        if orphan in (UNPOSTED, PARKED):  # no moderator decided it: ask again freely
            log.info("gender request %s is %s; closing it", pending.id, orphan)
            await requests.set_status(bot.db, pending.id, requests.FAILED)
            pending = None
        elif orphan == DELETED:
            await deny_deleted(bot, guild, pending)
            pending = None  # denied now (or handled meanwhile): no longer pending
    if error := requests.validate_request(profile, requested, pending is not None):
        return await reply(interaction, error)
    assert profile is not None and profile.gender is not None  # validate_request checked
    last = await requests.last_request_at(bot.db, user.id)
    if last is not None and datetime.now(UTC) - last < REQUEST_COOLDOWN:
        return await reply(interaction, "You asked recently; please wait an hour between requests.")
    if channel is None:
        return await reply(interaction, "Requests aren't set up yet. Please ask a moderator.")
    try:
        request_id = await requests.create(bot.db, user.id, requested, reason)
    except sqlite3.IntegrityError:  # a concurrent request won
        return await reply(interaction, "You already have a pending request.")
    try:
        message = await channel.send(
            embed=request_embed(user, profile.gender, requested, reason),
            view=decision_view(request_id),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        log.exception("could not post gender request %s", request_id)
        await requests.set_status(bot.db, request_id, requests.FAILED)
        return await reply(interaction, "Something went wrong. Please try again later.")
    await requests.set_message(bot.db, request_id, message.id)
    await reply(interaction, "Your request was sent to the moderators. You'll get a DM.")


def approvals_channel(guild: Any) -> Any:
    return live_text_channel(guild, names.MOD_APPROVALS)


UNPOSTED, PARKED, DELETED = "unposted", "parked", "deleted"


async def orphan_kind(guild: Any, request: requests.GenderRequest) -> str | None:
    """Why moderators can no longer act on a pending request: UNPOSTED (the bot
    stopped between saving and posting it), PARKED (its post is only in a
    #mod-approvals that /archive set aside, /setup having made a fresh one) or
    DELETED (its post is in no #mod-approvals). Unsure (no live #mod-approvals,
    or Discord errors) is None."""
    if requests.never_posted(request, datetime.now(UTC)):
        return UNPOSTED
    live = approvals_channel(guild)
    if live is None or request.message_id is None:
        return None
    parked = [
        c
        for c in guild.text_channels
        if c.name == names.MOD_APPROVALS
        and names.is_parked_category(getattr(c.category, "name", None))
    ]
    for kind, channel in [(None, live), *((PARKED, c) for c in parked)]:
        try:
            await channel.fetch_message(request.message_id)
        except discord.NotFound:
            continue
        except discord.HTTPException:
            return None
        return kind
    return DELETED


async def deny_deleted(bot: Any, guild: Any, request: requests.GenderRequest) -> None:
    """A moderator deleted the request's post (the bot never deletes them, and
    only moderators can see #mod-approvals): deny it like the Deny button does,
    and post a note there with an "Approve anyway" button to overrule that."""
    if not await requests.set_status(bot.db, request.id, requests.DENIED):
        return  # handled meanwhile (the delete event and /gender-request both saw it)
    log.info("gender request %s denied: its post was deleted", request.id)
    channel = approvals_channel(guild)
    if channel is not None:
        try:
            await channel.send(
                embed=deleted_embed(request),
                view=overrule_view(request.id),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            log.exception("could not post the denial note of gender request %s", request.id)
    await notify(bot, guild.get_member(request.user_id), request, False)


def caller_is_moderator(interaction: discord.Interaction) -> bool:
    return is_server_mod(interaction.user, bot_of(interaction).config)


async def handle_decision(interaction: discord.Interaction, request_id: int, approve: bool) -> None:
    bot, guild = bot_of(interaction), interaction.guild
    if guild is None:  # buttons only exist in #mod-approvals
        return
    if not caller_is_moderator(interaction):
        return await reply(interaction, "Only moderators can handle requests.")
    request = await requests.get(bot.db, request_id)
    if request is not None and request.user_id == interaction.user.id:
        return await reply(interaction, "Another moderator has to handle your own request.")
    _, status, _ = DECISIONS[approve]
    if request is None or not await requests.set_status(
        bot.db, request_id, status, interaction.user.id
    ):
        return await reply(interaction, "This request was already handled.")
    # acknowledge now: the role edits and DM below can outlast the 3 s deadline
    await interaction.response.defer()
    member = guild.get_member(request.user_id)
    note = await apply_approval(bot, member, request) if approve else None
    await interaction.edit_original_response(
        embed=handled_embed(interaction.message, approve, interaction.user),
        view=disabled_view(),
    )
    if note:
        await interaction.followup.send(note, ephemeral=True)
    await notify(bot, member, request, approve)


async def apply_approval(bot: Any, member: Any, request: requests.GenderRequest) -> str | None:
    """Give the requester the requested gender: profile, then roles. Returns a
    note for the moderator if the roles couldn't be changed. An exiled member
    gets no role (it would show them channels); their roles follow the
    profile once they are let out (cogs.exile.release)."""
    await store.set_gender(bot.db, request.user_id, request.requested, force=True)
    if member is None:  # a member who left gets the roles back on rejoin
        return None
    if await exile_store.is_exiled(bot.db, request.user_id):
        return "Profile updated; they're exiled, so their roles follow once they're let out."
    try:
        await apply_roles(member, gender_roles(request.requested, bot.config.roles))
    except discord.HTTPException:
        log.exception("gender roles for %s failed", request.user_id)
        return "Profile updated, but the roles couldn't be changed (check bot role order)."
    return None


async def handle_overrule(interaction: discord.Interaction, request_id: int) -> None:
    """The "Approve anyway" button on a request denied by deleting its post:
    approve it as the Approve button would, unless the member asked again since."""
    bot, guild = bot_of(interaction), interaction.guild
    if guild is None:  # buttons only exist in #mod-approvals
        return
    if not caller_is_moderator(interaction):
        return await reply(interaction, "Only moderators can handle requests.")
    request = await requests.get(bot.db, request_id)
    if request is None:  # purged with the member's data
        return await reply(interaction, "This request no longer exists.")
    if request.user_id == interaction.user.id:
        return await reply(interaction, "Another moderator has to handle your own request.")
    if not await requests.overrule(bot.db, request_id, interaction.user.id):
        current = await requests.get(bot.db, request_id)
        if current is not None and current.status == requests.APPROVED:
            return await reply(interaction, "This request was already approved.")
        return await reply(interaction, "The member has asked again since; handle that request.")
    await interaction.response.defer()
    member = guild.get_member(request.user_id)
    note = await apply_approval(bot, member, request)
    await interaction.edit_original_response(
        embed=handled_embed(interaction.message, True, interaction.user),
        view=disabled_view((OVERRULE_LABEL,)),
    )
    if note:
        await interaction.followup.send(note, ephemeral=True)
    await notify(bot, member, request, True)


async def notify(bot: Any, member: Any, request: requests.GenderRequest, approve: bool) -> None:
    """DM the requester; closed DMs or unknown users are not an error."""
    outcome = "approved" if approve else "denied"
    text = f"Your gender change request to **{GENDER_LABELS[request.requested]}** was {outcome}."
    try:
        user = member or await bot.fetch_user(request.user_id)
        await user.send(text)
    except discord.HTTPException:
        log.info("could not DM user %s about gender request", request.user_id)


# --- Cog ---------------------------------------------------------------------


class GenderRequests(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(DecisionButton, OverruleButton)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(DecisionButton, OverruleButton)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self.posts_deleted(payload.guild_id, [payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self.posts_deleted(payload.guild_id, payload.message_ids)

    async def posts_deleted(self, guild_id: int | None, message_ids: Any) -> None:
        """A pending request's post deleted: a moderator denied it (see
        deny_deleted). Missed while offline, /gender-request catches it later."""
        guild = self.bot.get_guild(guild_id) if guild_id is not None else None
        if guild is None:
            return
        for message_id in message_ids:
            request = await requests.pending_for_message(self.bot.db, message_id)
            if request is not None:
                await deny_deleted(self.bot, guild, request)

    @app_commands.command(name="gender-request", description="Ask moderators to change your gender")
    @app_commands.guild_only()
    @app_commands.describe(gender="The gender you want", reason="Optional note for moderators")
    @app_commands.choices(gender=GENDER_CHOICES)
    @per_member()
    async def gender_request(
        self,
        interaction: discord.Interaction,
        gender: app_commands.Choice[str],
        reason: app_commands.Range[str, 1, 500] | None = None,
    ) -> None:
        await handle_request(interaction, gender.value, reason)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(GenderRequests(bot))
