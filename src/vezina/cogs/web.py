"""Web cog: serves the bet page (vezina.web) on [web] host:port while the bot
runs; loaded only with [web] enabled (which needs [parlays] enabled).

The listener starts in cog_load and stops in cog_unload (the bot's close).
A port that can't be bound is logged and the bot carries on without the page:
moderation must not go down with it. aiohttp's access log is off: a bet
link's path is a secret (vezina-ojs).

`cleanup_loop` (hourly, from cog_load, served or not) deletes the bet links
no longer live (vezina.web.links delete_dead).

A bet link is a secret: one posted in the guild (a message moderation leaves
up, `on_clean_message`, or an edit) is revoked, the message deleted (quietly:
#mod-log skips it) and its author told by DM (`remove_posted_links`).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord
from aiohttp import web
from discord.ext import commands, tasks

from vezina.moderation.messages import message_text
from vezina.services.loops import survive
from vezina.services.quiet_deletes import mark as mark_quiet
from vezina.web import links
from vezina.web.app import make_app

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
CLEANUP_HOURS = 1
# the DM to a member whose message showed a bet link (`remove_posted_links`)
POSTED_OWN_LINK = (
    "That was your private bet link, so I removed it and turned it off. Open /bet for a new one."
)
POSTED_SOMEONES_LINK = "That was someone's private bet link, so I removed it."


class Web(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.runner: web.AppRunner | None = None  # set while the page is served

    async def cog_load(self) -> None:
        await self.serve()
        self.cleanup_loop.start()

    async def serve(self) -> None:
        """Listen on [web] host:port (`runner`), or log why not."""
        settings = self.bot.config.web
        runner = web.AppRunner(make_app(self.bot), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, settings.host, settings.port).start()
        except OSError:
            await runner.cleanup()
            log.exception(
                "the bet page could not listen on %s:%d; running without it",
                settings.host,
                settings.port,
            )
            return
        self.runner = runner
        host, port = runner.addresses[0][:2]
        log.info(
            "bet page listening on http://%s:%d (public URL %s)", host, port, settings.public_url
        )

    async def cog_unload(self) -> None:
        self.cleanup_loop.cancel()
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None

    @tasks.loop(hours=CLEANUP_HOURS)
    @survive
    async def cleanup_loop(self) -> None:
        if deleted := await links.delete_dead(self.bot.db, datetime.now(UTC)):
            log.info("deleted %d expired bet links", deleted)

    @commands.Cog.listener()
    async def on_clean_message(self, message: discord.Message, flagged: bool = False) -> None:
        await self.remove_posted_links(message)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        await self.remove_posted_links(payload.message)

    async def remove_posted_links(self, message: discord.Message) -> None:
        """A member's guild message showing bet links (links.posted_tokens):
        revoke them (links.revoke_posted), delete it and, when that deleted
        it, DM the author POSTED_OWN_LINK (one was theirs) or
        POSTED_SOMEONES_LINK. Tokens are never logged."""
        if message.guild is None or message.webhook_id or message.author.bot:
            return
        tokens = links.posted_tokens(message_text(message), self.bot.config.web.public_url)
        if not tokens:
            return
        owners = [await links.revoke_posted(self.bot.db, token) for token in tokens]
        names = ", ".join(links.short(links.token_hash(token)) for token in tokens)
        log.info(
            "bet links %s posted by %s in channel %s: revoked, removing the message",
            names,
            message.author.id,
            message.channel.id,
        )
        mark_quiet(self.bot, message.id)
        try:
            await message.delete()
        except discord.NotFound:
            return  # deleted meanwhile (by its author, or an earlier event of it)
        except discord.HTTPException as exc:
            log.warning("could not delete message %s showing bet links: %s", message.id, exc)
            return
        mine = message.author.id in owners
        try:
            await message.author.send(POSTED_OWN_LINK if mine else POSTED_SOMEONES_LINK)
        except discord.HTTPException:
            log.info("could not DM %s about the bet link they posted", message.author.id)

    @cleanup_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Vezina) -> None:
    if bot.config.web.enabled:  # off: no listener (Config refuses it without [parlays] enabled)
        await bot.add_cog(Web(bot))
