"""Gender change requests: /gender-request posts to #mod-approvals, where a
moderator approves or denies it with buttons.

The buttons are DynamicItems whose custom_id carries the request id
(`gender:approve:<id>`), so they keep working after a restart. Every click
re-reads the request from the DB, and set_status only succeeds on a pending
request, so each request is handled exactly once.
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
from vezina.onboarding import requests, store
from vezina.onboarding.flow import gender_roles
from vezina.permissions import is_server_mod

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


def request_embed(
    user: discord.abc.User, current: str, requested: str, reason: str | None
) -> discord.Embed:
    embed = discord.Embed(title="Gender change request", colour=discord.Colour.orange())
    embed.add_field(name="Member", value=f"{user.mention} ({user.id})", inline=False)
    embed.add_field(name="Current", value=GENDER_LABELS[current])
    embed.add_field(name="Requested", value=GENDER_LABELS[requested])
    embed.add_field(name="Reason", value=reason or "(none given)", inline=False)
    return embed


def handled_embed(message: discord.Message | None, approve: bool, moderator: Any) -> discord.Embed:
    """The original request embed, recoloured and stamped with the handler."""
    label, _, colour = DECISIONS[approve]
    embeds = message.embeds if message else []
    embed = embeds[0].copy() if embeds else discord.Embed(title="Gender change request")
    embed.colour = colour
    embed.add_field(name=f"{label} by", value=moderator.mention, inline=False)
    return embed


def disabled_view() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for label in ("Approve", "Deny"):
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


REQUEST_COOLDOWN = timedelta(hours=1)  # between requests (e.g. right after a denial)

# --- Handlers ----------------------------------------------------------------


async def reply(interaction: discord.Interaction, text: str) -> None:
    await interaction.response.send_message(text, ephemeral=True)


async def handle_request(
    interaction: discord.Interaction, requested: str, reason: str | None
) -> None:
    bot, user, guild = bot_of(interaction), interaction.user, interaction.guild
    if guild is None:  # guild-only command
        return
    profile = await store.get_profile(bot.db, user.id)
    has_pending = await requests.pending_for(bot.db, user.id) is not None
    if error := requests.validate_request(profile, requested, has_pending):
        return await reply(interaction, error)
    assert profile is not None and profile.gender is not None  # validate_request checked
    last = await requests.last_request_at(bot.db, user.id)
    if last is not None and datetime.now(UTC) - last < REQUEST_COOLDOWN:
        return await reply(interaction, "You asked recently; please wait an hour between requests.")
    channel = discord.utils.get(guild.text_channels, name=names.MOD_APPROVALS)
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
    note = None
    if approve:
        await store.set_gender(bot.db, request.user_id, request.requested, force=True)
        if member is not None:  # a member who left gets the roles back on rejoin
            try:
                await apply_roles(member, gender_roles(request.requested, bot.config.roles))
            except discord.HTTPException:
                log.exception("gender roles for %s failed", request.user_id)
                note = "Profile updated, but the roles couldn't be changed (check bot role order)."
    await interaction.edit_original_response(
        embed=handled_embed(interaction.message, approve, interaction.user),
        view=disabled_view(),
    )
    if note:
        await interaction.followup.send(note, ephemeral=True)
    await notify(bot, member, request, approve)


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
        self.bot.add_dynamic_items(DecisionButton)

    @app_commands.command(name="gender-request", description="Ask moderators to change your gender")
    @app_commands.guild_only()
    @app_commands.describe(gender="The gender you want", reason="Optional note for moderators")
    @app_commands.choices(gender=GENDER_CHOICES)
    async def gender_request(
        self,
        interaction: discord.Interaction,
        gender: app_commands.Choice[str],
        reason: app_commands.Range[str, 1, 500] | None = None,
    ) -> None:
        await handle_request(interaction, gender.value, reason)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(GenderRequests(bot))
