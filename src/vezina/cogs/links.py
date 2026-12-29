"""Link fixing (`[links] enabled`): embed proxies and tracking-parameter removal.

It acts on messages moderation leaves up (`on_clean_message`), never on raw
`on_message`, so a link moderation removes is never reposted. Modes
(`[links] mode`):

  repost - delete the message and re-send it, fixed, through a webhook under the
           member's name marked "(fixed link)". Falls back to reply when that
           can't be done cleanly: replies and forwards, a thread's starter
           message, stickers or polls, big attachments, missing permissions,
           too long once fixed, or a #news-feed post (cogs.feeds forwards it,
           which needs it to stay).
  reply  - reply with just the fixed links; the original's embeds are hidden
           when a link was proxied (its own preview would duplicate the fix).

A message moderation flagged LOW (`flagged`: reported quietly, not deleted) is
always fixed by reply: its #mod-reports report jumps to it, so the original
stays up as the evidence. Edits are never (re-)fixed.

Every fixed post is recorded (`linkfix.store`), so the member can remove it
with the "Delete fixed link" message command (only registered while enabled)
and moderation deletes it along with the original.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina.bot import bot_of
from vezina.feeds.mentions import is_news_feed
from vezina.linkfix import store
from vezina.linkfix.rewrite import (
    FoundLink,
    find_links,
    reply_text,
    rewrite_content,
    twitter_overrides,
)
from vezina.permissions import is_server_mod
from vezina.services.quiet_deletes import mark as mark_quiet
from vezina.services.text import MESSAGE_MAX, NO_PINGS  # fixed copies ping no one
from vezina.services.webhooks import (
    channel_webhook,
    forget_channel_webhook,
    member_webhook_name,
    send_webhook,
)

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
COG_NAME = "Links"
MENU_NAME = "Delete fixed link"
REPOST_SUFFIX = " (fixed link)"
MAX_REUPLOAD_BYTES = 10 * 1024 * 1024  # Discord's upload limit without boosts
REASON = "Vezina link fixing"


def can_repost(message: Any, perms: discord.Permissions, fixed_content: str) -> bool:
    if not (perms.manage_webhooks and perms.manage_messages):
        return False
    # cogs.feeds forwards a #news-feed post to each team it mentions, one at a
    # time: deleting it would make the later forwards fail
    if is_news_feed(message.channel):
        return False
    # a webhook can't reply or forward; stickers and polls can't be re-sent
    if message.reference is not None or message.stickers or getattr(message, "poll", None):
        return False
    # deleting a thread's starter message would break the thread / forum post
    if isinstance(message.channel, discord.Thread) and message.id == message.channel.id:
        return False
    if sum(a.size for a in message.attachments) > MAX_REUPLOAD_BYTES:
        return False
    return len(fixed_content) <= MESSAGE_MAX


def can_reply(channel: Any, perms: discord.Permissions) -> bool:
    if isinstance(channel, discord.Thread):
        return perms.send_messages_in_threads
    return perms.send_messages


class Links(commands.Cog, name=COG_NAME):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.menu: app_commands.ContextMenu | None = None
        if bot.config.links.enabled:
            self.menu = app_commands.ContextMenu(name=MENU_NAME, callback=self.delete_fixed)
            self.menu.guild_only = True
            bot.tree.add_command(self.menu)

    async def cog_unload(self) -> None:
        if self.menu is not None:
            self.bot.tree.remove_command(self.menu.name, type=self.menu.type)

    @commands.Cog.listener()
    async def on_clean_message(self, message: discord.Message, flagged: bool = False) -> None:
        config = self.bot.config.links
        if not config.enabled or message.guild is None or message.webhook_id:
            return
        if "http" not in message.content:
            return
        links = find_links(message.content, twitter_overrides(config.twitter_proxy))
        if not links:
            return
        perms = message.channel.permissions_for(message.guild.me)
        try:
            if config.mode == "repost" and not flagged:
                fixed = rewrite_content(message.content, links)
                if can_repost(message, perms, fixed) and await self.repost(message, fixed):
                    return
            if can_reply(message.channel, perms):
                await self.reply(message, links, perms)
        except discord.HTTPException as exc:
            log.warning("link fix failed in channel %s: %s", message.channel.id, exc)

    async def reply(
        self, message: discord.Message, links: list[FoundLink], perms: discord.Permissions
    ) -> None:
        sent = await message.reply(
            reply_text(links, MESSAGE_MAX), mention_author=False, allowed_mentions=NO_PINGS
        )
        await store.add(self.bot.db, sent.id, message.id, message.channel.id, message.author.id)
        if perms.manage_messages and any(link.proxied for link in links):
            await message.edit(suppress=True)

    async def repost(self, message: discord.Message, fixed_content: str) -> bool:
        """Re-send `message` fixed through the channel's webhook and delete it.
        False (nothing posted) when it can't, so the caller replies instead."""
        channel = message.channel
        thread = channel if isinstance(channel, discord.Thread) else None
        parent = channel.parent if isinstance(channel, discord.Thread) else channel
        if parent is None or not hasattr(parent, "create_webhook"):
            return False
        key = store.webhook_key(parent.id)
        author = message.author
        try:  # nothing is posted until send_webhook succeeds: any failure replies instead
            url = await channel_webhook(self.bot.db, key, parent, REASON)
            files = [await a.to_file(spoiler=a.is_spoiler()) for a in message.attachments]
            sent = await send_webhook(
                self.bot,
                url,
                content=fixed_content,
                username=member_webhook_name(author.display_name, REPOST_SUFFIX),
                avatar_url=author.display_avatar.url,
                files=files,
                thread=thread,
                allowed_mentions=NO_PINGS,
                wait=True,
            )
        except discord.NotFound:  # webhook deleted by hand: a new one next time
            await forget_channel_webhook(self.bot.db, key)
            return False
        except discord.HTTPException as exc:  # e.g. the channel's webhook limit
            log.info("link fix repost failed in channel %s: %s", channel.id, exc)
            return False
        if sent is None:
            return False
        await store.add(self.bot.db, sent.id, message.id, channel.id, author.id)
        mark_quiet(self.bot, message.id)  # replaced, not removed: #mod-log skips it
        try:
            await message.delete()
        except discord.HTTPException as exc:
            # gone meanwhile (the member deleted it), or it can't be deleted: retract
            # the copy rather than leave both; for the latter, reply instead
            await self.retract(sent)
            return isinstance(exc, discord.NotFound)
        return True

    async def retract(self, sent: Any) -> None:
        """Delete a fixed copy that must not stay, and forget it."""
        try:
            await sent.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            log.warning("could not retract fixed-link copy %s: %s", sent.id, exc)
            return
        await store.remove(self.bot.db, [sent.id])

    async def delete_fixed(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        """Message command: the member who posted the original (or anyone allowed
        to manage messages there) deletes a fixed-link post."""
        bot = bot_of(interaction)
        author_id = await store.author_of(bot.db, message.id)
        if author_id is None:
            await interaction.response.send_message(
                "That isn't a fixed-link message.", ephemeral=True
            )
            return
        user = interaction.user
        allowed = interaction.permissions.manage_messages or is_server_mod(user, bot.config)
        if user.id != author_id and not allowed:
            await interaction.response.send_message(
                "Only the member who posted it can delete that.", ephemeral=True
            )
            return
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            await interaction.response.send_message(
                f"Discord refused: {exc.text or exc}", ephemeral=True
            )
            return
        await store.remove(bot.db, [message.id])
        await interaction.response.send_message("Deleted.", ephemeral=True)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await store.remove(self.bot.db, [payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await store.remove(self.bot.db, payload.message_ids)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Links(bot))
