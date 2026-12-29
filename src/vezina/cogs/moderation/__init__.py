"""Moderation cog: run detectors on every message and act on the verdicts.

SECURITY: quarantine (mute until a moderator acts), delete, urgent @mention.
HIGH: mute (timeout) the author, delete the offending messages, and post a
report to #mod-reports that @mentions the moderator role. WARN: delete the
message, warn the member (DM, else a short self-deleting note in the channel)
and post a report with no mentions. LOW: post a report with no mentions; the
message stays up and still reaches the link fixer (`CLEAN_MESSAGE`, flagged).
A timeout, automatic or a report button's, never cuts a longer one short (a
quarantine's). The audit log's reason for an automatic timeout names the
detectors only: their reasons quote the flagged words, which #mod-log would
show as is.

What is scanned (vezina.moderation.messages): a message's text, a forwarded
message's and a poll's; its file names and descriptions (alt text) by the
word lists only (a file name isn't a link). A user-installed app's reply is
the message of the member whose app it is.

Deletions that come with a report are marked quiet (services.quiet_deletes):
#mod-log doesn't repost them, the report covers them without live links.
Deletions without one (a throttled repeat of an incident) still show there.

`Moderation` is put together from parts, a module each:
  buttons       the reports' buttons
  link_checks   VirusTotal, banned links and staff members' links (LinkChecks)
  quarantining  SECURITY's quarantines and their evidence (Quarantines)
  name_checks   thread titles and the names members show (NameChecks)
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands, tasks

from vezina import names
from vezina.cogs.moderation.base import CLEAN_MESSAGE, COG_NAME
from vezina.cogs.moderation.buttons import ReportButton, report_view
from vezina.cogs.moderation.link_checks import LinkChecks
from vezina.cogs.moderation.name_checks import NameChecks
from vezina.cogs.moderation.quarantining import Quarantines
from vezina.linkfix import store as linkfix_store
from vezina.moderation import unmask
from vezina.moderation.actions import (
    IncidentThrottle,
    MessageIndex,
    Response,
    keeps_longer_timeout,
    plan_response,
)
from vezina.moderation.detectors import (
    Detector,
    ExcessCussingDetector,
    MessageInfo,
    Severity,
    UserHistory,
    Verdict,
    build_detectors,
    evaluate,
    evaluate_edit,
)
from vezina.moderation.fetch import AttachmentFetcher
from vezina.moderation.filetypes import is_dangerous_name, sniff
from vezina.moderation.linkbans import BannedLinkDetector, LinkBans
from vezina.moderation.messages import (
    APP_REPLY_TYPES,
    USER_MESSAGE_TYPES,
    app_reply_as_invoker,
    describe_message,
    is_app_reply,
    judged,
    message_files,
    to_message_info,
)
from vezina.moderation.notice import action_notice, warning_notice
from vezina.moderation.reports import WORD_DETECTORS, create_report, report_embed
from vezina.moderation.virustotal import build_link_scanner, shown_links
from vezina.moderation.wordlists import Wordlists, WordMatcher
from vezina.permissions import is_server_mod, moderator_roles
from vezina.services import quiet_deletes
from vezina.services.guild import live_text_channel
from vezina.services.loops import survive
from vezina.services.text import NO_PINGS, REASON_MAX, clip
from vezina.web import links

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
PING_SPACING = timedelta(seconds=60)
SCANNED_MAX = 5000  # remembered message scans (edits of older messages are re-scanned)
CHANNEL_WARNING_SECONDS = 20  # a warning posted in the channel (DMs closed) then goes


def detected_reason(message: discord.Message, response: Response) -> str:
    """Why a message the detectors acted on has its links left unchecked."""
    deleted = "deleted" if message.id in response.delete_ids else "left up"
    return f"detectors acted on it ({', '.join(response.detectors)}; {deleted})"


class Moderation(LinkChecks, Quarantines, NameChecks, commands.Cog, name=COG_NAME):
    def __init__(self, bot: Vezina, wordlists: Wordlists | None = None) -> None:
        self.bot = bot
        self.detectors = build_detectors(
            bot.config.moderation, wordlists or Wordlists.load(bot.config.moderation.datasets_dir)
        )
        self.history = UserHistory()
        self.throttle = IncidentThrottle()
        self.index = MessageIndex()
        self.scanned: dict[int, int] = {}  # message id -> hash of the content last scanned
        self.last_ping: datetime | None = None
        self.fetcher = AttachmentFetcher()
        # None: no VirusTotal API key, links aren't looked up
        virustotal = bot.config.virustotal
        self.link_scanner = (
            build_link_scanner(
                virustotal,
                bot.db,
                self.on_flagged_link,
                post_of=self.posted_link,
                on_over_budget=self.on_unchecked_links,
                on_given_up=self.on_virustotal_given_up,
                on_quota_spent=self.on_virustotal_quota_spent,
                on_key_refused=self.on_virustotal_key_refused,
                own_hosts=links.page_hosts(bot.config.web.public_url),
                describe=describe_message,
                link_bans=self.link_bans,
            )
            if virustotal.api_key
            else None
        )
        if self.link_scanner is None:
            log.info("VirusTotal link checks off: no api key")
        else:
            log.info(
                "VirusTotal link checks on (threshold %d engines, min malicious %d, "
                "%d requests a minute / %d a day / %d a month, %d requests per member "
                "an hour / %d a day, clean results kept %d day(s))",
                virustotal.threshold,
                virustotal.min_malicious,
                virustotal.requests_per_minute,
                virustotal.requests_per_day,
                virustotal.requests_per_month,
                virustotal.member_lookups_per_hour,
                virustotal.member_requests_per_day,
                virustotal.clean_cache_days,
            )
        self.first_posts = {}
        self.banned_link_detector: BannedLinkDetector | None = None
        self.resume_links: asyncio.Task[None] | None = None  # deferred checks, once ready

    def link_bans(self) -> LinkBans | None:
        """The banned links (`Vezina.link_bans`, loaded before the cogs); None
        on a bot without them."""
        return getattr(self.bot, "link_bans", None)

    def active_detectors(self) -> list[Detector]:
        """`detectors` and `banned_link` on the bot's banned links (`link_bans`,
        looked up per message); only `detectors` on a bot without them."""
        bans = self.link_bans()
        if bans is None:
            return self.detectors
        if self.banned_link_detector is None or self.banned_link_detector.bans is not bans:
            self.banned_link_detector = BannedLinkDetector(bans)
        return [*self.detectors, self.banned_link_detector]

    def reload_wordlists(self, wordlists: Wordlists | None = None) -> None:
        """Rebuild the detectors from the data files (after /wordlist add/remove)."""
        config = self.bot.config.moderation
        self.detectors = build_detectors(config, wordlists or Wordlists.load(config.datasets_dir))

    def profanity_matcher(self) -> WordMatcher | None:
        """The excess-cussing detector's matcher (profanity.txt less /wordlist
        removals, rebuilt by `reload_wordlists`): the swear jar counts with it,
        so the two never disagree."""
        found = (d.matcher for d in self.detectors if isinstance(d, ExcessCussingDetector))
        return next(found, None)

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(ReportButton)
        self.prune.start()
        self.renew_quarantines.start()
        if self.link_scanner is not None:
            self.resume_links = asyncio.create_task(self.resume_link_checks())

    async def resume_link_checks(self) -> None:
        """Retry deferred VirusTotal checks (a restart's too) once connected: a
        flagged one fetches its messages."""
        await self.bot.wait_until_ready()
        if self.link_scanner is not None:
            self.link_scanner.resume()

    async def cog_unload(self) -> None:
        self.prune.cancel()
        self.renew_quarantines.cancel()
        if self.resume_links is not None:
            self.resume_links.cancel()
        self.bot.remove_dynamic_items(ReportButton)
        await self.fetcher.close()
        if self.link_scanner is not None:
            await self.link_scanner.close()

    def first_scan(self, info: MessageInfo) -> bool:
        """Remember what was scanned per message; False if this exact content was
        already checked (Discord sends edits for link previews too)."""
        key = hash((info.content, info.attachment_filenames))
        if self.scanned.get(info.message_id) == key:
            return False
        self.scanned[info.message_id] = key
        while len(self.scanned) > SCANNED_MAX:
            self.scanned.pop(next(iter(self.scanned)))
        return True

    def hide_tokens(self, text: str) -> str:
        """`text` as moderation shows it to staff (reports, quarantine
        evidence), its bet link tokens hidden (links.mask_tokens): a token is
        a secret. What is scanned and checked is the message as written; the
        logs and #mod-log hide tokens themselves (vezina.logs, modlog.record)."""
        return links.mask_tokens(text, self.bot.config.web.public_url)

    def log_unchecked(
        self,
        message: discord.Message,
        info: MessageInfo | None,
        reason: str,
        level: int = logging.INFO,
    ) -> None:
        """Log why the message's links aren't checked on VirusTotal (when it has any)."""
        if not log.isEnabledFor(level):
            return
        content = (info or to_message_info(message)).content
        if urls := unmask.extract_urls(content):
            log.log(
                level,
                "VirusTotal: not checking %s (%s): %s",
                shown_links(urls),
                describe_message(message),
                reason,
            )

    def dispatch_clean(self, message: discord.Message, *, flagged: bool = False) -> None:
        """Hand a message left up to CLEAN_MESSAGE listeners (the link fixer);
        an app's reply isn't the member's to repost."""
        if is_app_reply(message):
            return
        if flagged:
            self.bot.dispatch(CLEAN_MESSAGE, message, flagged=True)
        else:
            self.bot.dispatch(CLEAN_MESSAGE, message)

    def member_message(self, message: discord.Message) -> discord.Message | None:
        """`message` as a server member's to moderate: theirs, or a user-installed
        app's reply to them (`app_reply_as_invoker`); None for a DM, a bot's or
        a server-installed app's message."""
        if message.guild is None:
            return None
        if message.author.bot:
            reply = app_reply_as_invoker(message)
            if reply is None:
                self.log_unchecked(message, None, "author is a bot", logging.DEBUG)
            return reply
        return message if isinstance(message.author, discord.Member) else None

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        found = self.member_message(message)
        if found is None:
            return
        message = found
        author = message.author
        kinds = APP_REPLY_TYPES if is_app_reply(message) else USER_MESSAGE_TYPES
        if getattr(message, "type", discord.MessageType.default) not in kinds:
            return  # pins, thread notices, boosts: not something the member wrote
        if is_server_mod(author, self.bot.config):
            info = to_message_info(message)
            self.first_scan(info)  # its link-preview edit isn't checked again
            # flagged: stays up, but its report must keep pointing at it
            self.dispatch_clean(message, flagged=await self.check_staff_links(message, info))
            return
        self.index.add(message.id, message.channel.id)
        info = to_message_info(message)
        self.first_scan(info)
        if kinds := await self.sniff_kinds(message_files(message)):
            info = replace(info, attachment_kinds=kinds)
        verdicts = evaluate(self.active_detectors(), info, self.history)
        verdicts = judged(message, [*verdicts, *self.file_name_verdicts(message, info)])
        if not verdicts:
            self.dispatch_clean(message)
            self.scan_links(message, info)
            return
        response = self.respond(author.id, verdicts)
        await self.apply(message, verdicts, response)
        if response.severity is Severity.LOW and not response.delete_ids:
            # stays up, so still fixed; flagged: its report must keep pointing at it
            self.dispatch_clean(message, flagged=True)
            self.scan_links(message, info)
        else:
            self.log_unchecked(message, info, detected_reason(message, response))

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        """Re-check edited content: posting clean text and editing in a slur or a
        phishing link must not slip past the content detectors."""
        message = self.member_message(payload.message)
        if message is None:
            return
        author = message.author
        info = to_message_info(message)
        if not self.first_scan(info):
            return
        # an edit can't add a file: the message's were checked when it was posted
        if is_server_mod(author, self.bot.config):
            await self.check_staff_links(message, info, files=False)
            return
        verdicts = judged(message, evaluate_edit(self.active_detectors(), info))
        if not verdicts:
            self.scan_links(message, info, files=False)
            return
        response = self.respond(author.id, verdicts)
        await self.apply(message, verdicts, response)
        if not response.delete_ids:
            self.scan_links(message, info, files=False)
        else:
            self.log_unchecked(message, info, detected_reason(message, response))

    def file_name_verdicts(self, message: discord.Message, info: MessageInfo) -> list[Verdict]:
        """The word detectors' verdicts (WORD_DETECTORS) on the message's file
        names and descriptions (alt text). Only those: read as text, a file
        name like "discord-gift.png" would pass for a link."""
        files = message_files(message)
        names = [t for f in files for t in (f.filename, getattr(f, "description", None)) if t]
        if not names:
            return []
        words = [d for d in self.active_detectors() if d.name in WORD_DETECTORS]
        verdicts = evaluate_edit(words, replace(info, content="\n".join(names)))
        return [replace(v, reason=f"file name or description: {v.reason}") for v in verdicts]

    async def sniff_kinds(self, files: list[Any]) -> tuple[str, ...]:
        """What each attachment really is (filetypes.sniff of its first bytes),
        "" when unknown; () when nothing was fetched. Files whose name already
        says program/archive aren't fetched: their name is enough."""
        urls = [None if is_dangerous_name(a.filename) else getattr(a, "url", None) for a in files]
        if not any(urls):
            return ()

        async def kind(url: str | None) -> str:
            head = await self.fetcher.head(url) if url else None
            return sniff(head) if head else ""

        results = await asyncio.gather(*map(kind, urls), return_exceptions=True)
        return tuple(r if isinstance(r, str) else "" for r in results)

    def plan(self, verdicts: Sequence[Verdict]) -> Response:
        """What `verdicts` call for (`plan_response`), repeats included."""
        return plan_response(verdicts, self.bot.config.moderation.timeout_minutes)

    def respond(self, user_id: int, verdicts: Sequence[Verdict]) -> Response:
        """What `verdicts` on `user_id` call for now: `plan`, less what a repeat
        of an incident already had (`IncidentThrottle`)."""
        return self.throttle.admit(user_id, self.plan(verdicts), discord.utils.utcnow())

    async def apply(
        self, message: discord.Message, verdicts: list[Verdict], response: Response
    ) -> None:
        """Timeout first (stops the spree), then keep evidence (quarantine), then
        delete, then report."""
        problems = []
        if (
            response.should_timeout
            and isinstance(message.author, discord.Member)
            and not await self.time_out(message.author, response)
        ):
            problems.append("Timeout failed (missing permission?).")
        gathered = None
        if response.quarantine:  # download first: CDN links die with the messages
            gathered = await self.gather_evidence(message, response.delete_ids)
        # with a report, #mod-log needn't repost them; without one, it must
        await self.delete_messages(message, response.delete_ids, quiet=response.should_report)
        evidence = None
        if response.quarantine:  # encrypting is slow: only once the files are gone
            evidence = await self.pack_evidence(message, gathered)
            if evidence is None:
                problems.append("Could not keep the evidence (see the logs).")
        report_id = None
        if response.should_report:
            report_id = await self.post_report(message, verdicts, response, problems)
        if response.quarantine:
            await self.quarantine(message, response, report_id, evidence)
        if response.should_timeout:  # once per incident, not per message of a burst
            await self.notify(message, response)
        elif response.warn:
            await self.warn(message, response)

    async def time_out(self, member: discord.Member, response: Response) -> bool:
        """Time `member` out for `response`, unless a longer timeout (a
        quarantine's, a moderator's) already runs: never cut short. The audit
        log's reason names the detectors, not their reasons: those quote the
        flagged words, and #mod-log shows it unspoilered. False if refused."""
        duration = timedelta(minutes=response.timeout_minutes)
        if keeps_longer_timeout(member.timed_out_until, duration, discord.utils.utcnow()):
            log.info("member %s already timed out for longer: kept", member.id)
            return True
        reason = clip("Vezina auto-moderation: " + ", ".join(response.detectors), REASON_MAX)
        try:
            await member.timeout(duration, reason=reason)
        except discord.HTTPException as exc:
            log.warning("could not time out %s: %s", member.id, exc)
            return False
        return True

    async def warn(self, message: discord.Message, response: Response) -> None:
        """Tell the member why their message was removed, and about /feedback: by
        DM, else (DMs closed) a note in the channel that deletes itself."""
        if message.guild is None:
            return
        channel_name = getattr(message.channel, "mention", "a channel")
        text = warning_notice(message.guild.name, channel_name, response.detectors)
        try:
            await message.author.send(text)
            return
        except discord.HTTPException:
            pass
        try:
            await message.channel.send(
                f"{message.author.mention} {text}",
                delete_after=CHANNEL_WARNING_SECONDS,
                allowed_mentions=discord.AllowedMentions(users=[message.author]),
            )
        except discord.HTTPException:
            log.info("could not warn %s about a removed message", message.author.id)

    async def notify(self, message: discord.Message, response: Response) -> None:
        """Tell the member privately (DM) what Vezina did and about /feedback.
        Closed DMs are fine: the report still reaches the moderators."""
        if message.guild is None:
            return
        text = action_notice(
            message.guild.name,
            getattr(message.channel, "mention", "a channel"),
            response.detectors,
            response.timeout_minutes,
            len(response.delete_ids),
        )
        if text is not None:
            await self.dm_member(message.author, text)

    async def delete_messages(
        self, message: discord.Message, ids: tuple[int, ...], *, quiet: bool
    ) -> None:
        """Delete these messages and the link fixer's reposts/replies of them (an
        earlier message of a burst may already have been reposted). `quiet`: a
        report covers them, so #mod-log leaves them out."""
        if message.guild is None:
            return
        targets = [(i, self.index.channel_of(i) or message.channel.id) for i in ids]
        targets += await linkfix_store.posts_for(self.bot.db, ids)
        for message_id, channel_id in targets:
            channel = message.guild.get_channel_or_thread(channel_id)
            if (
                channel is None
                and channel_id == message.channel.id
                and isinstance(message.channel, discord.Thread)
            ):
                channel = message.channel  # fetched: an archived thread isn't cached
            if isinstance(channel, discord.abc.Messageable):
                await self.delete_one(channel, message_id, quiet=quiet)

    async def delete_one(self, channel: Any, message_id: int, *, quiet: bool) -> bool:
        """Delete message `message_id` in `channel` (`quiet`: marked for #mod-log
        to leave out); whether it was deleted (not already gone, not refused)."""
        if quiet:
            quiet_deletes.mark(self.bot, message_id)
        try:
            await channel.get_partial_message(message_id).delete()
        except discord.NotFound:
            log.info("message %s already gone, not deleted", message_id)
            return False
        except discord.Forbidden:
            log.info("no permission to delete message %s", message_id)
        except discord.HTTPException as exc:
            log.warning("could not delete message %s: %s", message_id, exc)
        else:
            return True
        quiet_deletes.unmark(self.bot, message_id)  # a moderator's later delete must show
        return False

    async def post_report(
        self,
        message: discord.Message,
        verdicts: list[Verdict],
        response: Response,
        problems: list[str],
    ) -> int | None:
        """Post the report to #mod-reports; returns its id (None: no channel)."""
        if message.guild is None:
            return None  # only guild messages are moderated
        # what was scanned: a forwarded message's text is in its snapshots, not content
        return await self.send_report(
            message.guild,
            message.author,
            verdicts,
            response,
            jump_url=message.jump_url,
            text=to_message_info(message).content,
            message_id=message.id,
            problems=problems,
        )

    async def send_report(
        self,
        guild: discord.Guild,
        author: Any,
        verdicts: list[Verdict],
        response: Response,
        *,
        jump_url: str,
        text: str,
        message_id: int | None,
        problems: list[str],
        title: str | None = None,
        name_action: str | None = None,
    ) -> int | None:
        """Post a report on `author` (what they wrote: `text`, at `jump_url`) to
        #mod-reports; returns its id (None: no channel). `title`: the report's
        own, when not about a message; `name_action`: what was done to a
        flagged name. Bet link tokens are hidden in what it shows and stores
        (`hide_tokens`: the text, and the reasons quoting a link)."""
        if response.severity is None:
            return None  # a report always has a severity
        text = self.hide_tokens(text)
        verdicts = [replace(v, reason=self.hide_tokens(v.reason)) for v in verdicts]
        channel = live_text_channel(guild, names.MOD_REPORTS)
        if channel is None:
            log.warning(
                "no #%s channel in %s; report for %s dropped", names.MOD_REPORTS, guild, author
            )
            return None
        content, mentions = None, NO_PINGS
        now = discord.utils.utcnow()
        # one moderator ping (every moderator role) per PING_SPACING across all
        # reports: N alt accounts posting at once mustn't mean N pings (later
        # reports still arrive). A security alert always pings.
        recent_ping = self.last_ping is not None and now - self.last_ping < PING_SPACING
        if response.quarantine:
            content = f"🚨 **Security alert**: {author.mention} quarantined"
        if response.ping_moderators and (response.quarantine or not recent_ping):
            self.last_ping = now
            roles = moderator_roles(guild, self.bot.config)
            if not roles:
                log.warning(
                    "no moderator role found (%r, IDs %s); report sent without ping",
                    self.bot.config.roles.moderator,
                    list(self.bot.config.roles.moderator_role_ids),
                )
            else:
                ping = " ".join(role.mention for role in roles)
                content = f"{ping} {content}" if content else ping
                mentions = discord.AllowedMentions(everyone=False, users=False, roles=roles)
        report_id = await create_report(
            self.bot.db,
            author.id,
            response.severity,
            "; ".join(map(self.hide_tokens, response.reasons)),
            message_id,
        )
        embed = report_embed(author, verdicts, response, jump_url, text, report_id=report_id)
        if title is not None:
            embed.title = title
        if name_action:
            embed.add_field(name="Name", value=name_action, inline=False)
        if problems:
            embed.add_field(name="Problems", value="\n".join(problems), inline=False)
        try:
            await channel.send(
                content=content,
                embed=embed,
                allowed_mentions=mentions,
                view=report_view(response.severity, report_id, author.id),
            )
        except discord.HTTPException as exc:
            log.warning("could not post report #%s: %s", report_id, exc)
        return report_id

    async def handled(self, action: str, user_id: int) -> None:
        """A moderator's report button acted on `user_id`: Unmute forgets their
        incidents, Ban drops their deferred link checks (and deletes the
        messages those leave unchecked)."""
        if action == "unmute":
            self.throttle.clear(user_id)
        elif action == "ban":
            await self.delete_unchecked_posts(user_id, await self.drop_link_checks(user_id))

    async def dm_member(self, member: discord.User | discord.Member, text: str) -> None:
        """DM `member` what Vezina did; closed DMs are logged, nothing more."""
        try:
            await member.send(text)
        except discord.HTTPException:
            log.info("could not DM %s about an auto-moderation action", member.id)

    @tasks.loop(minutes=5)
    @survive
    async def prune(self) -> None:
        now = discord.utils.utcnow()
        self.history.prune(now)
        self.throttle.prune(now)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Moderation(bot))
