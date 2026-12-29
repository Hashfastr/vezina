"""Web cog: serves the bet page (vezina.web) on [web] host:port while the bot
runs; loaded only with [web] enabled (which needs [parlays] enabled).

The listener starts in cog_load and stops in cog_unload (the bot's close).
A port that can't be bound is logged and the bot carries on without the page:
moderation must not go down with it. aiohttp's access log is off: a bet
link's path is a secret (vezina-ojs). A connection idle or sending a request
this slowly is closed after KEEPALIVE_SECONDS (aiohttp's default is about an
hour).

`cleanup_loop` (hourly, from cog_load, served or not) deletes the bet links
no longer live (vezina.web.links delete_dead).

A bet link is a secret: one shown in any guild message is revoked as it is
posted (`on_message`, whatever moderation does with the message); one in a
member's message moderation leaves up (`on_clean_message`) or edits in is
revoked, the message deleted (quietly: #mod-log skips it) and its author told
by DM (`remove_posted_links`). Moderation's reports, #mod-log and the logs
hide the tokens they show (links.mask_tokens, vezina.logs BetTokenFilter).

With [web] off no cog loads, so nothing would revoke a link posted meanwhile:
every live link is revoked at startup instead (`setup`, links.revoke_all).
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
from vezina.services.quiet_deletes import unmark as unmark_quiet
from vezina.web import links
from vezina.web.app import make_app

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
CLEANUP_HOURS = 1
KEEPALIVE_SECONDS = 75.0  # a connection with no complete request is closed after this
# the DM to a member whose message showed a bet link (`posted_link_notice`):
# whose link, and what was done (REMOVED, or NOT_REMOVED when the delete failed)
POSTED_OWN_LINK = "That was your private bet link, so I {done}. Open /bet for a new one."
POSTED_OWN_BET_LINK = (
    "That was the private link to your placed bet, so I {done}. "
    "Your bet still counts, but that page is gone for good."
)
POSTED_SOMEONES_LINK = "That was someone's private bet link, so I {done}."
REMOVED = "removed it and turned it off"
NOT_REMOVED = "turned it off (I couldn't remove your message)"
TOLD_MAX = 1000  # messages remembered as told about (`Web.told`)


def posted_link_notice(revoked: list[links.RevokedLink], author_id: int, *, removed: bool) -> str:
    """The DM to `author_id`, whose message showed the `revoked` links: about
    their own slip's link (/bet makes a new one), else their placed bet's
    (its page is gone for good), else someone else's."""
    own = [link for link in revoked if link.user_id == author_id]
    if any(link.parlay_id is None for link in own):
        text = POSTED_OWN_LINK
    else:
        text = POSTED_OWN_BET_LINK if own else POSTED_SOMEONES_LINK
    return text.format(done=REMOVED if removed else NOT_REMOVED)


class Web(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.runner: web.AppRunner | None = None  # set while the page is served
        # messages whose author was told (`remove_posted_links`): a message and
        # its link preview's edit, neither deleted, get one DM
        self.told: dict[int, None] = {}

    async def cog_load(self) -> None:
        await self.serve()
        self.cleanup_loop.start()

    async def serve(self) -> None:
        """Listen on [web] host:port (`runner`), or log why not."""
        settings = self.bot.config.web
        runner = web.AppRunner(
            make_app(self.bot), access_log=None, keepalive_timeout=KEEPALIVE_SECONDS
        )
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
    async def on_message(self, message: discord.Message) -> None:
        """Revoke the bet links any guild message shows (but the bot's own), as
        it is posted: `on_clean_message` only gets the messages moderation
        leaves up, and one it removes (or fails to) must not keep its link live."""
        me = self.bot.user
        if message.guild is None or (me is not None and message.author.id == me.id):
            return
        for token in links.posted_tokens(message_text(message), self.bot.config.web.public_url):
            if await links.revoke(self.bot.db, token):
                log.info(
                    "bet link %s shown in message %s by %s in channel %s: revoked",
                    links.short(links.token_hash(token)),
                    message.id,
                    message.author.id,
                    message.channel.id,
                )

    @commands.Cog.listener()
    async def on_clean_message(self, message: discord.Message, flagged: bool = False) -> None:
        await self.remove_posted_links(message)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        await self.remove_posted_links(payload.message)

    async def remove_posted_links(self, message: discord.Message) -> None:
        """A member's guild message showing bet links (links.posted_tokens):
        revoke them (links.revoke_posted), delete it and DM the author
        (`posted_link_notice`), once per message, the delete failed or not.
        Token-shaped links to no link (none, or deleted once dead) open
        nothing: such a message stays. Tokens are never logged."""
        if message.guild is None or message.webhook_id or message.author.bot:
            return
        tokens = links.posted_tokens(message_text(message), self.bot.config.web.public_url)
        revoked = [r for t in tokens if (r := await links.revoke_posted(self.bot.db, t))]
        if not revoked:
            return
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
            unmark_quiet(self.bot, message.id)  # #mod-log must show a later delete of it
            log.warning("could not delete message %s showing bet links: %s", message.id, exc)
            removed = False
        else:
            removed = True
        if message.id in self.told:
            return
        self.told[message.id] = None
        while len(self.told) > TOLD_MAX:
            self.told.pop(next(iter(self.told)))
        notice = posted_link_notice(revoked, message.author.id, removed=removed)
        try:
            await message.author.send(notice)
        except discord.HTTPException:
            log.info("could not DM %s about the bet link they posted", message.author.id)

    @cleanup_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Vezina) -> None:
    if bot.config.web.enabled:  # Config refuses it without [parlays] enabled
        await bot.add_cog(Web(bot))
    elif revoked := await links.revoke_all(bot.db):  # off: nothing revokes a posted one
        log.info("[web] is off: turned off %d bet links", revoked)
