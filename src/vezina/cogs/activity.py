"""Activity log: what happens in Discord, at INFO on the `vezina.activity` logger.

Logged: slash commands and buttons/selects used (who, where, which options),
members joining, leaving and being banned, their role changes, channels
created and deleted, and the messages the bot itself posts in the server.
Web requests (NHL API, feeds) are kept out of the INFO log instead
(vezina.logs). Members are named as `name (id)`.

Private details stay out:
- role changes leave out the age and gender roles;
- PRIVATE_COMMANDS (/feedback: it is anonymous) aren't logged at all;
- OPTIONLESS_COMMANDS (/report: whom and what is for the moderators) are
  logged without their options;
- buttons whose custom_id carries an answer (REDACTED_BUTTONS: the retired
  onboarding age and gender choices, still on older messages, team moderator
  ballots, which the bot clears when a vote closes) are logged by their
  generic part only, e.g. "pressed onboarding:age button";
- the bot's DMs are logged as "bot sent a DM", without recipient or text (they
  may answer private requests), at DEBUG only: /updates sends one per
  subscriber per game post (cogs.game_updates logs one line per post);
- the bot's posts in staff channels (#mod-log, #mod-reports, #mod-approvals and
  the rest of the Staff category) are logged by channel and size only: they
  quote deleted messages, reports and minor-role notes, and the journald log
  is outside the privacy retention;
- other members' messages aren't logged at all.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina import names
from vezina.privacy import private_roles
from vezina.services.text import clip

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger("vezina.activity")
# anonymous commands: not logged
PRIVATE_COMMANDS = frozenset({"feedback"})
OPTIONLESS_COMMANDS = frozenset({"report"})
# custom_id prefixes whose rest is the member's answer: logged as the prefix only
REDACTED_BUTTONS = ("onboarding:age:", "onboarding:gender:", "teammod:vote:")
PREVIEW = 80  # characters of a bot message shown
# staff channels whose bot posts are logged without their text (with the Staff category)
STAFF_CHANNELS = frozenset({names.MOD_LOG, names.MOD_REPORTS, names.MOD_APPROVALS})


def who(user: Any) -> str:
    return f"{getattr(user, 'name', '?')} ({getattr(user, 'id', '?')})"


def where(channel: Any) -> str:
    name = getattr(channel, "name", None)
    return f"#{name}" if name else "a DM"


def is_private_command(name: str) -> bool:
    """Whether `name` (a qualified name, e.g. "feedback") is private."""
    return name.split(" ")[0] in PRIVATE_COMMANDS


def button_label(custom_id: str) -> str:
    """How a pressed component is logged: its custom_id, or for REDACTED_BUTTONS
    just the generic part ("onboarding:age button")."""
    for prefix in REDACTED_BUTTONS:
        if custom_id.startswith(prefix):
            return f"{prefix.rstrip(':')} button"
    return custom_id


def command_options(interaction: Any) -> str:
    """' key=value ...' of a command's options."""
    data = getattr(interaction, "data", None) or {}
    options = data.get("options") or []
    while options and options[0].get("type") in (1, 2):  # subcommand (group): go inside
        options = options[0].get("options") or []
    parts = [f"{o.get('name')}={o.get('value')!r}" for o in options if "value" in o]
    return (" " + " ".join(parts)) if parts else ""


def role_change(before: list[Any], after: list[Any], private: set[str]) -> str | None:
    """'+Added -Removed' between two role lists, leaving out `private` roles."""
    old = {r.name for r in before} - private
    new = {r.name for r in after} - private
    added = sorted(new - old)
    removed = sorted(old - new)
    if not added and not removed:
        return None
    return " ".join([*(f"+{r}" for r in added), *(f"-{r}" for r in removed)])


def is_staff_channel(channel: Any) -> bool:
    """Whether `channel` (or, for a thread, its parent) is a staff channel:
    STAFF_CHANNELS or anything in the Staff category."""
    channel = getattr(channel, "parent", None) or channel
    category = getattr(getattr(channel, "category", None), "name", None)
    return getattr(channel, "name", None) in STAFF_CHANNELS or category == names.STAFF


def message_size(message: Any) -> str:
    """How big a bot message is, without what it says: '84 chars, 1 embed'."""
    parts = [f"{len(message.content or '')} chars"]
    for count, what in ((len(message.embeds), "embed"), (len(message.attachments), "file")):
        if count:
            parts.append(f"{count} {what}{'s' if count > 1 else ''}")
    return ", ".join(parts)


def message_preview(message: Any) -> str:
    """What a bot message shows: its text, else its first embed's title."""
    text = (message.content or "").replace("\n", " ")
    if not text and message.embeds:
        text = f"[embed] {message.embeds[0].title or ''}".strip()
    if not text and message.attachments:
        text = f"[file] {message.attachments[0].filename}"
    return clip(text, PREVIEW)


class Activity(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: app_commands.Command[Any, ..., Any] | app_commands.ContextMenu,
    ) -> None:
        name = command.qualified_name
        if is_private_command(name):
            return
        log.info(
            "/%s%s by %s in %s",
            name,
            "" if name.split(" ")[0] in OPTIONLESS_COMMANDS else command_options(interaction),
            who(interaction.user),
            where(interaction.channel),
        )

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type is not discord.InteractionType.component:
            return
        custom_id = (interaction.data or {}).get("custom_id", "?")
        log.info(
            "pressed %s by %s in %s",
            button_label(str(custom_id)),
            who(interaction.user),
            where(interaction.channel),
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        log.info("member joined: %s", who(member))

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        log.info("member left: %s", who(member))

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.abc.User) -> None:
        log.info("member banned: %s", who(user))

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.abc.User) -> None:
        log.info("member unbanned: %s", who(user))

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        change = role_change(list(before.roles), list(after.roles), private_roles(self.bot.config))
        if change:
            log.info("roles of %s: %s", who(after), change)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        category = getattr(channel.category, "name", None)
        log.info("channel created: #%s%s", channel.name, f" in {category}" if category else "")

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        log.info("channel deleted: #%s", channel.name)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if self.bot.user is None or message.author.id != self.bot.user.id:
            return
        if getattr(message, "guild", None) is None:  # a DM: who and what stay private
            log.debug("bot sent a DM")
            return
        if is_staff_channel(message.channel):  # deleted text, reports, minor notes
            log.info("bot posted in %s (%s)", where(message.channel), message_size(message))
            return
        log.info("bot posted in %s: %s", where(message.channel), message_preview(message))


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Activity(bot))
