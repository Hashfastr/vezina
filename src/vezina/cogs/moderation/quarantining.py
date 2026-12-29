"""The Moderation cog's quarantines, for SECURITY verdicts (Quarantines).

Attachments are sniffed (first 64 KiB) before the
detectors run; on a verdict the files are downloaded into an encrypted ZIP
(vezina.moderation.evidence) before the messages are deleted, posted after the
report and saved beside the database. Only files up to the ZIP's cap (the
upload limit, at most evidence.ZIP_MAX_BYTES) are downloaded, for at most
fetch.EVIDENCE_SECONDS: a bigger one is listed by name and size, no hash, so
the messages go quickly. The member stays timed out, renewed hourly, until
Unmute or Ban on a report (or a moderator lifting the timeout).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
from datetime import timedelta
from typing import NamedTuple

import discord
from discord.ext import commands, tasks

from vezina import names
from vezina.cogs.moderation.base import ModerationBase
from vezina.moderation import quarantine, unmask
from vezina.moderation.actions import QUARANTINE_MINUTES, Response
from vezina.moderation.evidence import (
    Download,
    Evidence,
    build_evidence,
    evidence_dir,
    evidence_messages,
    evidence_text,
    save,
    zip_limit,
)
from vezina.moderation.messages import message_files, to_message_info
from vezina.modlog import record
from vezina.services.guild import live_text_channel, main_guild
from vezina.services.loops import survive
from vezina.services.text import MESSAGE_MAX, NO_PINGS

log = logging.getLogger(__name__)
EVIDENCE_POSTS_MAX = 5  # evidence listing posted as text (the files refused): at most this many


class Gathered(NamedTuple):
    """A quarantine's evidence before it is packed (`build_evidence`)."""

    files: list[Download]
    limit: int  # the ZIP's size limit: nothing bigger was downloaded
    links: list[str]


class Quarantines(ModerationBase):
    """Quarantining a member: evidence, the hourly renewal, a rejoin."""

    async def _messages(
        self, message: discord.Message, ids: tuple[int, ...]
    ) -> list[discord.Message]:
        """`message` and the other messages named by `ids` that can still be
        read (the bot's message cache, else fetched), for evidence."""
        wanted = set(ids) - {message.id}
        found = {m.id: m for m in getattr(self.bot, "cached_messages", ()) if m.id in wanted}
        for message_id in sorted(wanted - found.keys()):
            channel_id = self.index.channel_of(message_id)
            if channel_id is None or message.guild is None:
                continue
            channel = message.guild.get_channel_or_thread(channel_id)
            if not isinstance(channel, discord.abc.Messageable):
                continue
            with contextlib.suppress(discord.HTTPException):
                found[message_id] = await channel.fetch_message(message_id)
        return [message, *(found[i] for i in sorted(found))]

    async def gather_evidence(
        self, message: discord.Message, ids: tuple[int, ...]
    ) -> Gathered | None:
        """Download the files and gather the links of the messages about to be
        deleted (their CDN links die with them): (downloads, size limit, links).
        None if that failed."""
        if message.guild is None:
            return None
        try:
            messages = await self._messages(message, ids)
            files = [(a.filename, a.url, a.size) for m in messages for a in message_files(m)]
            # bet link tokens hidden: the evidence is shown to staff
            urls = [u for m in messages for u in unmask.extract_urls(to_message_info(m).content)]
            links = [self.hide_tokens(u) for u in urls]
            limit = zip_limit(message.guild.filesize_limit)  # nothing bigger is downloaded
            return Gathered(await self.fetcher.download_all(files, keep=limit), limit, links)
        except Exception:
            log.exception("could not collect quarantine evidence for %s", message.author.id)
            return None

    async def pack_evidence(
        self, message: discord.Message, gathered: Gathered | None
    ) -> Evidence | None:
        """The encrypted ZIP and listing (in a thread: ZipCrypto is pure Python)."""
        if gathered is None:
            return None
        try:
            return await asyncio.to_thread(build_evidence, *gathered)
        except Exception:
            log.exception("could not pack quarantine evidence for %s", message.author.id)
            return None

    async def quarantine(
        self,
        message: discord.Message,
        response: Response,
        report_id: int | None,
        evidence: Evidence | None,
    ) -> None:
        """Record the quarantine (renewed until a moderator ends it), post and
        save the evidence, log it; then delete the member's messages whose
        links are no longer checked (`delete_unchecked_posts`)."""
        author = message.author
        await quarantine.add(self.bot.db, author.id, report_id)
        dropped = await self.drop_link_checks(author.id)
        path = None
        if evidence is not None and evidence.zip_bytes is not None:
            path = await self.save_evidence(author.id, report_id, evidence.zip_bytes)
        if evidence is not None:
            await self.post_evidence(message, report_id, evidence)
        line = f"🚨 {author.mention} quarantined: {', '.join(response.detectors)}"
        files = [*(evidence.stored if evidence else ()), *(evidence.left_out if evidence else ())]
        record(
            self.bot,
            "quarantine",
            line,
            action="start",
            user_id=author.id,
            report_id=report_id,
            detectors=response.detectors,
            reasons=response.reasons,
            message_ids=response.delete_ids,
            files=[{"name": f.name, "size": f.size, "sha256": f.sha256} for f in files],
            links=list(evidence.links) if evidence else [],
            evidence_path=str(path) if path else None,
        )
        await self.delete_unchecked_posts(author.id, dropped, deleted=response.delete_ids)

    async def save_evidence(
        self, user_id: int, report_id: int | None, zip_bytes: bytes
    ) -> str | None:
        directory = evidence_dir(self.bot.config)
        if directory is None:
            return None
        stamp = discord.utils.utcnow().strftime("%Y%m%dT%H%M%S")
        name = f"{stamp}-report{report_id or 0}-{user_id}.zip"
        try:
            return str(await asyncio.to_thread(save, directory, name, zip_bytes))
        except OSError as exc:
            log.warning("could not save quarantine evidence %s: %s", name, exc)
            return None

    async def post_evidence(
        self, message: discord.Message, report_id: int | None, evidence: Evidence
    ) -> None:
        """The ZIP, file hashes and defanged links, in #mod-reports after the report."""
        guild = message.guild
        channel = guild and live_text_channel(guild, names.MOD_REPORTS)
        empty = evidence.zip_bytes is None and not evidence.left_out and not evidence.links
        if not channel or empty:
            return
        text = evidence_text(report_id, evidence)
        files = []
        if len(text) > MESSAGE_MAX:  # many links: the list goes in a text file
            files.append(discord.File(io.BytesIO(text.encode()), filename="evidence.txt"))
            text = text.split("\n", 1)[0] + " (list attached)"
        if evidence.zip_bytes is not None:
            name = f"evidence-{report_id or 0}.zip"
            files.append(discord.File(io.BytesIO(evidence.zip_bytes), filename=name))
        try:
            await channel.send(text, files=files, allowed_mentions=NO_PINGS)
            return
        except discord.HTTPException as exc:
            log.warning("could not post quarantine evidence: %s", exc)
        # e.g. the ZIP refused as too big: the hashes and links still go, as text
        posts = evidence_messages(report_id, evidence, MESSAGE_MAX, " (files not attached)")
        if len(posts) > EVIDENCE_POSTS_MAX:
            more = len(posts) - EVIDENCE_POSTS_MAX + 1
            posts = posts[: EVIDENCE_POSTS_MAX - 1]
            posts.append(f"(+{more} more message(s) of evidence: in the bot's journal)")
        for post in posts:
            try:
                await channel.send(post, allowed_mentions=NO_PINGS)
            except discord.HTTPException as exc:
                log.warning("could not post quarantine evidence text: %s", exc)
                return

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """A quarantined member who left and came back is muted again; a
        newcomer's display name is checked (`check_display_name`)."""
        if member.bot:
            return
        if await quarantine.is_quarantined(self.bot.db, member.id):
            await self.renew(member)
            line = f"🚨 {member.mention} rejoined: still quarantined"
            record(self.bot, "quarantine", line, action="rejoin", user_id=member.id)
        await self.check_display_name(member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """A moderator lifting a quarantined member's timeout by hand ends the
        quarantine (otherwise the renewal would mute them again)."""
        if not before.is_timed_out() or after.is_timed_out():
            return
        if await quarantine.remove(self.bot.db, after.id):
            line = f"🔓 Quarantine of {after.mention} ended: timeout removed by hand"
            record(self.bot, "quarantine", line, action="end", user_id=after.id)

    async def renew(self, member: discord.Member) -> None:
        try:
            await member.timeout(
                timedelta(minutes=QUARANTINE_MINUTES),
                reason="Vezina quarantine: muted until a moderator acts on the report",
            )
        except discord.HTTPException as exc:
            log.warning("could not renew the quarantine of %s: %s", member.id, exc)

    @tasks.loop(hours=1)
    @survive
    async def renew_quarantines(self) -> None:
        """Keep quarantined members' timeouts from running out (28 days at most)."""
        guild = main_guild(self.bot)
        if guild is None:
            return
        now = discord.utils.utcnow()
        for user_id in sorted(await quarantine.quarantined_ids(self.bot.db)):
            member = guild.get_member(user_id)
            if member is None or not quarantine.needs_renewal(member.timed_out_until, now):
                continue
            # read again: an Unmute since the list was read would be undone
            if await quarantine.is_quarantined(self.bot.db, user_id):
                await self.renew(member)

    @renew_quarantines.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()
