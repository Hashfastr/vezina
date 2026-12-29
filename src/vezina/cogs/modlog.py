"""#mod-log: moderator actions, joins and leaves, deleted messages; one line each.

Lines are batched every FLUSH_SECONDS into as few plain messages as fit (no
embeds, no webhooks, no pings), and once more when the cog unloads (a
shutdown or reload), so the last batch isn't lost. Everything shown, plus message edits, bulk
deletes with their text and every audit-log entry, also goes to the journal
(vezina.modlog.journal) for later lookback. A message's bet link tokens are
hidden in both (vezina.web.links mask_tokens).

Moderator actions come from Discord's audit log (on_audit_log_entry_create:
needs the bot's View Audit Log permission; /setup says when it is missing),
so actions taken by hand in Discord are logged as well as the bot's.
The age and gender roles stay out of both, as in the activity log.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands, tasks

from vezina import names
from vezina.modlog import COG_NAME
from vezina.modlog.format import (
    AuditInfo,
    audit_line,
    delete_line,
    join_line,
    leave_line,
    pack,
    stamp,
    without_private_roles,
)
from vezina.privacy import private_roles
from vezina.services.guild import live_text_channel, main_guild
from vezina.services.loops import survive
from vezina.services.text import NO_PINGS
from vezina.web import links

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
FLUSH_SECONDS = 5
PENDING_MAX = 500  # lines kept while #mod-log can't be posted to (all are journaled)


def audit_info(entry: Any) -> AuditInfo:
    """Plain data from a discord.AuditLogEntry. The raw changes and target id
    are read from the entry's payload: JSON as Discord sent it."""
    action = entry.action
    extra = entry.extra
    target_id = getattr(entry, "_target_id", None)
    if target_id is None:
        try:  # discord.py builds Object(id=None) for a channel entry without a target
            target_id = getattr(entry.target, "id", None)
        except (TypeError, ValueError):
            target_id = None
    return AuditInfo(
        action=getattr(action, "name", str(action)),
        user_id=entry.user_id,
        target_id=target_id,
        reason=entry.reason,
        changes=list(getattr(entry, "_changes", None) or []),
        channel_id=getattr(getattr(extra, "channel", None), "id", None),
        count=getattr(extra, "count", None),
        rule=getattr(extra, "automod_rule_name", None),
    )


def message_data(message: Any, public_url: str) -> dict[str, Any]:
    """A message for the journal, bet link tokens hidden (`public_url`: [web]'s)."""
    return {
        "message_id": message.id,
        "channel_id": message.channel.id,
        "author_id": message.author.id,
        "author": str(message.author),
        "content": links.mask_tokens(message.content, public_url),
        "attachments": [a.url for a in message.attachments],
        "created_at": message.created_at,
    }


async def audit_permission_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step: the audit-log lines need View Audit Log."""
    if guild.me.guild_permissions.view_audit_log:
        return None
    return (
        f"⚠️ Give the bot View Audit Log (Server Settings → Roles) so #{names.MOD_LOG} "
        "shows bans, timeouts and deletions by moderators."
    )


class ModLog(commands.Cog, name=COG_NAME):
    setup_steps = ((40, audit_permission_step),)  # run by /setup (cogs.setup)

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.pending: list[str] = []

    async def cog_load(self) -> None:
        self.flush.start()

    async def cog_unload(self) -> None:
        """Stop the loop, then post what is still queued: on a shutdown
        (SIGTERM included, see bot.serve) or a reload the last batch would
        otherwise be lost."""
        self.flush.cancel()
        try:
            await self.post_pending()
        except Exception:  # never stop the rest of the shutdown
            log.exception("could not post the last #%s batch", names.MOD_LOG)

    def queue(self, line: str, when: datetime | None = None) -> None:
        """Post `line` to #mod-log with the next batch."""
        self.pending.append(f"{stamp(when or datetime.now(UTC))} {line}")
        del self.pending[:-PENDING_MAX]

    def journal(self, kind: str, **data: Any) -> None:
        self.bot.journal.write(kind, **data)

    @tasks.loop(seconds=FLUSH_SECONDS)
    @survive
    async def flush(self) -> None:
        await self.post_pending()

    async def post_pending(self) -> None:
        if not self.pending:
            return
        guild = main_guild(self.bot)
        channel = live_text_channel(guild, names.MOD_LOG) if guild else None
        if channel is None:  # (an archived #mod-log doesn't count)
            return  # kept (bounded) until /setup creates it
        chunks, self.pending = pack(self.pending), []
        for i, chunk in enumerate(chunks):
            try:
                await channel.send(chunk, allowed_mentions=NO_PINGS, suppress_embeds=True)
            except discord.HTTPException:
                log.exception("could not post to #%s; retrying", names.MOD_LOG)
                self.pending = [*chunks[i:], *self.pending][-PENDING_MAX:]
                return

    @flush.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    # --- Members ---------------------------------------------------------------

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        now = datetime.now(UTC)
        self.journal("join", user_id=member.id, name=str(member), account_created=member.created_at)
        days = self.bot.config.moderation.new_account_days
        self.queue(join_line(member.id, str(member), member.created_at, now, days), now)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        self.journal("leave", user_id=member.id, name=str(member), joined_at=member.joined_at)
        self.queue(leave_line(member.id, str(member)))

    # --- Messages --------------------------------------------------------------

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.guild_id is None:
            return
        quiet = self.bot.quiet_deletes.consume(payload.message_id)
        message = payload.cached_message
        if message is None:
            self.journal(
                "delete", message_id=payload.message_id, channel_id=payload.channel_id, cached=False
            )
            return
        if message.author.bot:  # the bot's own posts, webhooks (fixed links, skrum)
            return
        data = message_data(message, self.bot.config.web.public_url)
        self.journal("delete", **data, quiet=quiet)
        if not quiet:
            files = len(message.attachments)
            self.queue(delete_line(message.author.id, message.channel.id, data["content"], files))

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        """Journal only: the audit log's purge entry is the #mod-log line."""
        if payload.guild_id is None:
            return
        public_url = self.bot.config.web.public_url
        cached = [message_data(m, public_url) for m in payload.cached_messages if not m.author.bot]
        self.journal(
            "bulk_delete",
            channel_id=payload.channel_id,
            message_ids=sorted(payload.message_ids),
            messages=cached,
        )

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        """Journal only: what a message said before and after an edit."""
        after = payload.message
        if payload.guild_id is None or after.author.bot:
            return
        before = payload.cached_message
        if before is not None and before.content == after.content:
            return  # an embed or pin update, not an edit
        public_url = self.bot.config.web.public_url  # bet link tokens hidden
        self.journal(
            "edit",
            message_id=after.id,
            channel_id=after.channel.id,
            author_id=after.author.id,
            author=str(after.author),
            before=links.mask_tokens(before.content, public_url) if before is not None else None,
            after=links.mask_tokens(after.content, public_url),
        )

    # --- Audit log ---------------------------------------------------------------

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        info = audit_info(entry)
        private = private_roles(self.bot.config)
        self.journal(
            "audit",
            action=info.action,
            actor_id=info.user_id,
            actor=str(entry.user) if entry.user else None,
            target_id=info.target_id,
            reason=info.reason,
            changes=without_private_roles(info.changes, private),
            channel_id=info.channel_id,
            count=info.count,
            rule=info.rule,
        )
        bot_id = self.bot.user.id if self.bot.user else None
        line = audit_line(info, bot_id, private, datetime.now(UTC))
        if line:
            self.queue(line)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(ModLog(bot))
