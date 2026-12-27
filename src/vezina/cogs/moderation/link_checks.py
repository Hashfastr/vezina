"""The Moderation cog's link checks: VirusTotal, banned links and staff
members' links (LinkChecks).

With a `[virustotal] api_key`, links in messages left up (new or edited) are
checked on VirusTotal in the background (vezina.moderation.virustotal), and so
are a new message's risky uploaded files (a web page, SVG, PDF or Office
document: `vt_skip.risky_file`, as their links); a link
scoring at least the threshold is `malicious_link`, judged per poster when the
verdict arrives (bots skipped; staff reported only, see below):
  SECURITY (quarantine)  the link clickable (or the file uploaded), posted
                         first, or within LINK_WAVE of the first post (a spam
                         wave of hacked accounts)
  HIGH (delete, report)  the link quoted (in code or defanged: no one can
                         click it, a member warning others), inside another
                         link (a redirect's destination), or reposted later
                         in the burst (likely someone asking "is this a scam?")
A clickable post over LINK_BURST after the burst's first starts a new burst.
A message is judged as it reads when the verdict arrives (an edit event's
message is read again: the bot's cached one, else fetched).
A link that can't be checked now (queue full, the poster over
`member_lookups_per_hour`, quota spent, VirusTotal pausing us, no verdict) is
deferred, kept in the database, and checked later; its message stays up
meanwhile. When a deferred link is flagged, each message that posted it is
fetched again (an archived thread's too): one still there is acted on as
above, one gone gets a LOW report (the link is banned either way). A message
that no longer has the link when the verdict arrives (edited out) counts as
gone. A deleted message the link fixer reposted or replied to isn't gone: its
copies (which carry the link) are acted on as the poster's message; the
fixer's copies of a gone one are deleted. A member over their hourly or daily
VirusTotal requests gets a LOW report (links deferred), once an hour; a
message pushing out the member's oldest deferred checks past
MEMBER_DEFERRED_MAX gets a LOW `link_flood` report each time; one with links
given up for being over MESSAGE_LINKS_MAX in it is removed (WARN `link_flood`,
as `too_many_links`: decoys could choose which links go unchecked). Checks
given up for good (deferred over DEFERRED_MAX_AGE, an uploaded file's signed
link expired) leave their messages up: one #mod-log line per batch jumps to
them; VirusTotal refusing the API key is told in #mod-log once (until it
answers again). Quarantining or banning a member (Ban on a report) drops
their deferred and queued checks, and deletes the messages of theirs those
leave unchecked (likely more variants of the bad link), quietly, with one
#mod-log line naming the links (defanged). Every log line about a
message's links names them (defanged).
A flagged link is banned (vezina.moderation.linkbans, `Vezina.link_bans`), so
its next post, or an edit adding it, is caught at once by `banned_link`
(SECURITY clickable, HIGH quoted or named without its scheme) and never
looked up again. A link a moderator unbanned (`/links remove`) is allowed:
never looked up again, and if VirusTotal flags it anyway (a check already
under way) it isn't banned and its posts are only reported (LOW).

Staff (moderators, administrators, the owner) skip every detector and action,
but their links are still checked: against the banned links and for fake
Discord links (vezina.moderation.impersonation) at once, and on VirusTotal
like anyone's. A banned, fake or flagged staff link is never deleted,
muted or quarantined: it only gets a LOW report in #mod-reports (no DM, no
ping). A flagged link is still banned: it is malicious whoever posted it.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

import discord

from vezina.cogs.moderation.base import ModerationBase
from vezina.linkfix import store as linkfix_store
from vezina.moderation import unmask
from vezina.moderation.actions import Response
from vezina.moderation.clickable import QUOTED
from vezina.moderation.detectors import MessageInfo, Severity, UserHistory, Verdict
from vezina.moderation.impersonation import DiscordLookalikeDetector
from vezina.moderation.linkbans import BannedLinkDetector
from vezina.moderation.messages import (
    app_reply_as_invoker,
    carries_link,
    clickable_links,
    describe_message,
    judged,
    posted_at,
    report_only_reply,
    risky_files_text,
)
from vezina.moderation.nested import with_nested_urls
from vezina.moderation.virustotal import (
    DEFERRED_MAX_AGE,
    LINKS_SHOWN,
    MEMBER_DEFERRED_MAX,
    MESSAGE_LINKS_MAX,
    PostedLink,
    Score,
    SpentQuota,
    UncheckedLinks,
    shown_links,
)
from vezina.modlog import record
from vezina.permissions import is_server_mod
from vezina.services.defang import defang_for_code, defang_url

log = logging.getLogger(__name__)
MALICIOUS_LINK = "malicious_link"  # detector name of a VirusTotal-flagged link
UNCHECKED_LINKS = "unchecked_links"  # detector name: over the member's VirusTotal budget
LINK_FLOOD = "link_flood"  # detector name: links given up, never checked on VirusTotal
# a flagged link's report on a message gone (or the link edited out): no text
GONE_LINK_MESSAGE = "(message gone, or the link edited out)"
LINK_WAVE = timedelta(minutes=10)  # clickable posts this soon after the first: quarantined
LINK_BURST = timedelta(hours=1)  # a flagged link posted this long after the first: new burst
FIRST_POSTS_MAX = 1000  # remembered bursts of flagged links


@dataclass(frozen=True)
class PostAuthor:
    """A reported poster no longer in the server: their id and mention."""

    id: int

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"


def by_author[T](items: Iterable[T], author_id: Callable[[T], int]) -> dict[int, list[T]]:
    """`items` grouped by their author's id, in order."""
    grouped: dict[int, list[T]] = {}
    for item in items:
        grouped.setdefault(author_id(item), []).append(item)
    return grouped


def post_jump_url(post: PostedLink) -> str:
    """Where `post`'s message is (or was)."""
    return f"https://discord.com/channels/{post.guild_id}/{post.channel_id}/{post.message_id}"


def response_action(response: Response) -> str:
    """What `apply` does for `response`, in a word or two for the log."""
    if response.quarantine:
        return "quarantine"
    if response.delete_ids and response.should_report:
        return "delete+report"
    if response.delete_ids:
        return "delete (repeat: no report)"
    if response.should_report:
        return "report"
    return "nothing (repeat)"


def why_high(url: str, messages: list[discord.Message]) -> str:
    """Why posting flagged `url` in `messages` is HIGH, not SECURITY: a late
    repost, a redirect's destination, or quoted."""
    if any(url in clickable_links(m) for m in messages):
        return f"reposted over {LINK_WAVE.seconds // 60} min after the first"
    if any(url in with_nested_urls(clickable_links(m)) for m in messages):
        return "inside another link"
    return QUOTED


class LinkChecks(ModerationBase):
    """Checking the links of messages left up (see the module docstring)."""

    def scan_links(
        self, message: discord.Message, info: MessageInfo, *, files: bool = True
    ) -> None:
        """Queue the links of a message left up for VirusTotal (never waits),
        with `files` its risky uploaded files too (`risky_files_text`: a web
        page, PDF or document uploaded is checked like its link pasted)."""
        if self.link_scanner is None:
            self.log_unchecked(message, info, "VirusTotal off (no api key)")
            return
        uploaded = risky_files_text(message) if files else ""
        urls = list(
            dict.fromkeys([*unmask.extract_urls(info.content), *unmask.extract_urls(uploaded)])
        )
        bans = self.link_bans() if urls else None
        if bans is not None and (allowed := [u for u in urls if bans.allowed(u)]):
            log.info(
                "VirusTotal: not checking %s (%s): unbanned by a moderator",
                shown_links(allowed),
                describe_message(message),
            )
            urls = [u for u in urls if u not in allowed]
        if urls:
            # Discord serves files only to their signed links
            signed = {**unmask.signed_cdn_urls(info.content), **unmask.signed_cdn_urls(uploaded)}
            self.link_scanner.submit(message, urls, member=message.author.id, signed=signed)

    async def check_staff_links(
        self, message: discord.Message, info: MessageInfo, *, files: bool = True
    ) -> bool:
        """A staff member's message: no detectors, no actions, but a banned link
        or a fake Discord link in it is reported at once (report only) and its
        links (and, with `files`, risky files) are queued for VirusTotal
        (`on_malicious_link` reports a flagged one). Returns whether a report
        was filed."""
        urls = unmask.extract_urls(info.content)
        if urls:
            log.info(
                "VirusTotal: checking %s (%s): staff: report only",
                shown_links(urls),
                describe_message(message),
            )
        bans = self.link_bans()
        ban = None
        verdicts: list[Verdict] = []
        if bans is not None:
            ban = bans.find_in_text(info.content)
        if ban is not None:
            shown = defang_for_code(ban.target)
            whole = " (whole site)" if ban.host_wide else ""
            reason = f"staff posted a banned link: `{shown}`{whole} ({ban.origin})"
            log.info(
                "banned link %s (%s) in %s -> reported only (staff)",
                ban.label,
                ban.origin,
                describe_message(message),
            )
            verdicts.append(Verdict(Severity.LOW, reason, BannedLinkDetector.name, (message.id,)))
        lookalike = next(
            (d for d in self.detectors if d.name == DiscordLookalikeDetector.name), None
        )
        if lookalike is not None and (found := lookalike.check(info, UserHistory())) is not None:
            log.info("fake Discord link in %s -> reported only (staff)", describe_message(message))
            reason = f"staff link {found.reason}"
            verdicts.append(Verdict(Severity.LOW, reason, found.detector, (message.id,)))
        if verdicts:
            await self.report_staff_link(message, *verdicts)
        if urls or (files and risky_files_text(message)):
            self.scan_links(message, info, files=files)
        return bool(verdicts)

    async def report_staff_link(self, message: discord.Message, *verdicts: Verdict) -> None:
        """A LOW report on a staff member's link (or an unbanned one): never a
        delete, timeout, quarantine, DM or ping. Not throttled: each one is
        worth a look."""
        await self.post_report(message, list(verdicts), self.plan(verdicts), [])

    def posted_link(self, message: discord.Message) -> PostedLink:
        """What a deferred VirusTotal check keeps of `message` to find it again."""
        return PostedLink(
            guild_id=message.guild.id if message.guild else 0,
            channel_id=message.channel.id,
            message_id=message.id,
            author_id=message.author.id,
            posted_at=posted_at(message),
            staff=is_server_mod(message.author, self.bot.config),
        )

    def staff_now(self, message: discord.Message) -> bool:
        """The author is (by their roles now) a moderator, administrator or owner."""
        author = message.author
        member = message.guild.get_member(author.id) if message.guild else None
        return is_server_mod(member or author, self.bot.config)

    def link_severities(self, url: str, messages: list[discord.Message]) -> dict[int, Severity]:
        """Message id -> what posting flagged `url` in it calls for: SECURITY when
        clickable (or an uploaded file) within LINK_WAVE of its burst's first
        post, else HIGH."""
        posted = {m.id: posted_at(m) for m in messages}
        clickable = sorted(
            (m for m in messages if url in clickable_links(m)), key=lambda m: posted[m.id]
        )
        first = self.first_posts.get(url)
        severities = dict.fromkeys(posted, Severity.HIGH)
        for message in clickable:
            when = posted[message.id]
            if first is None or when - first > LINK_BURST:
                first = when
            if when - first <= LINK_WAVE:
                severities[message.id] = Severity.SECURITY
        if first is not None:
            self.first_posts.pop(url, None)
            self.first_posts[url] = first
            while len(self.first_posts) > FIRST_POSTS_MAX:
                self.first_posts.pop(next(iter(self.first_posts)))
        return severities

    async def on_flagged_link(
        self,
        url: str,
        score: Score,
        messages: list[discord.Message],
        posts: list[PostedLink],
    ) -> None:
        """VirusTotal flags `url`, posted in `messages` and in the deferred
        `posts`: those still there (and still carrying it, as they read now)
        are fetched and acted on with the messages, the gone ones reported."""
        known = {m.id for m in messages}
        deferred = [p for p in posts if p.message_id not in known]
        found, gone = await self.fetch_posts(url, deferred)
        current = []
        for posted in messages:
            message = await self.current_message(posted)
            if carries_link(message, url):
                current.append(message)
            else:
                log.info(
                    "VirusTotal flagged %s: %s: link edited out",
                    defang_url(url),
                    describe_message(message),
                )
                gone.append(self.posted_link(message))
        await self.on_malicious_link(url, score, [*current, *found], gone)

    async def current_message(self, message: discord.Message) -> discord.Message:
        """`message` as it reads now: an edit event's message never changes,
        so the bot's cached one (discord.py edits it in place), else fetched;
        `message` itself when it can't be read (deleted: as it was posted).
        Its author stays `message`'s (an app reply's invoker)."""
        now = discord.utils.get(getattr(self.bot, "cached_messages", ()), id=message.id)
        if now is None:
            try:
                now = await message.channel.fetch_message(message.id)
            except discord.HTTPException:
                return message
        if now is message:
            return message
        current = copy.copy(now)
        current.author = message.author
        return current

    async def post_channel(self, post: PostedLink) -> Any:
        """The channel (or thread) `post` is in: the cached one, else fetched
        (an archived thread isn't cached); None when gone or unreadable."""
        guild = self.bot.get_guild(post.guild_id)
        if guild is None:
            return None
        channel = guild.get_channel_or_thread(post.channel_id)
        if channel is not None:
            return channel
        try:
            return await self.bot.fetch_channel(post.channel_id)
        except (discord.HTTPException, discord.InvalidData) as exc:
            log.info("channel %s of %s not fetched: %s", post.channel_id, post, exc)
            return None

    async def fetch_posts(
        self, url: str, posts: list[PostedLink]
    ) -> tuple[list[discord.Message], list[PostedLink]]:
        """The messages of `posts` (of flagged `url`) still there and still
        carrying it, and the posts that are gone (or can't be read, or had the
        link edited out). A deleted message the link fixer reposted (or
        replied to) isn't gone: its copies stand in for it (`fixer_copies`)."""
        found: list[discord.Message] = []
        gone: list[PostedLink] = []
        shown = defang_url(url)
        for post in posts:
            channel = await self.post_channel(post)
            if not isinstance(channel, discord.abc.Messageable):
                log.info("VirusTotal flagged %s: %s: channel gone", shown, post)
                gone.append(post)
                continue
            try:
                fetched = await channel.fetch_message(post.message_id)
            except discord.NotFound:
                if copies := await self.fixer_copies(post):
                    log.info(
                        "VirusTotal flagged %s: %s: message gone, the link fixer's copy of it "
                        "still up (%s)",
                        shown,
                        post,
                        ", ".join(f"message {m.id}" for m in copies),
                    )
                    found += copies
                else:
                    log.info("VirusTotal flagged %s: %s: message gone", shown, post)
                    gone.append(post)
                continue
            except discord.HTTPException as exc:
                log.warning("VirusTotal flagged %s: %s: could not fetch it: %s", shown, post, exc)
                gone.append(post)
                continue
            # a user-installed app's reply is its invoker's, as when it was posted
            message = app_reply_as_invoker(fetched) or fetched
            if not carries_link(message, url):
                log.info("VirusTotal flagged %s: %s: link edited out", shown, post)
                gone.append(post)
                continue
            found.append(message)
        return found, gone

    async def fixer_copies(self, post: PostedLink) -> list[discord.Message]:
        """The link fixer's copies (its repost or reply, `linkfix.store`) of
        `post`'s deleted message still up, each as its poster's own message:
        the flagged link lives on in them (a repost replaces the message).
        None when the poster left the server: `on_malicious_link` deletes them
        with the gone post."""
        guild = self.bot.get_guild(post.guild_id)
        poster = guild.get_member(post.author_id) if guild is not None else None
        if poster is None:
            return []
        copies = []
        for message_id, channel_id in await linkfix_store.posts_for(self.bot.db, [post.message_id]):
            channel = await self.post_channel(replace(post, channel_id=channel_id))
            if not isinstance(channel, discord.abc.Messageable):
                continue
            try:
                fetched = await channel.fetch_message(message_id)
            except discord.HTTPException:
                continue
            stand_in = copy.copy(fetched)  # the fixer's (a webhook's or the bot's)
            stand_in.author = poster
            copies.append(stand_in)
        return copies

    async def on_malicious_link(
        self,
        url: str,
        score: Score,
        messages: list[discord.Message],
        gone: list[PostedLink] | None = None,
    ) -> None:
        """VirusTotal flags `url`: ban it, then act on each member who posted it
        (SECURITY or HIGH, see the module docstring), every message of theirs
        with it deleted; staff who posted it are only reported, bots skipped.
        `gone`: posts of it already deleted (or edited), reported only; the
        link fixer's copies of them (which may still show it) are deleted."""
        shown = defang_for_code(url)
        bans = self.link_bans()
        if bans is not None and bans.allowed(url):
            await self.report_allowed_link(shown, score, messages, gone or [])
            return
        await self.ban_flagged_link(url, score)
        for post in gone or []:
            if not post.staff:
                await self.delete_fixer_copies(post)
        await self.report_gone_link_posts(shown, score, gone or [])
        members, staff = [], []
        for message in messages:
            if message.author.bot:
                log.info("VirusTotal flagged %s: %s skipped: bot", shown, describe_message(message))
            elif self.staff_now(message):
                staff.append(message)
            else:
                members.append(message)
        await self.report_flagged_staff_links(shown, score, staff)
        severities = self.link_severities(url, members)
        flagged = f"VirusTotal: {score} engines flag `{shown}`"
        for author_id, posted in by_author(members, lambda m: m.author.id).items():
            for message in posted:
                self.index.add(message.id, message.channel.id)
            ids = tuple(sorted({m.id for m in posted}))
            severity = max(severities[m.id] for m in posted)
            reason = flagged
            if severity is not Severity.SECURITY:
                reason += f" ({why_high(url, posted)})"
            verdict = Verdict(severity, reason, MALICIOUS_LINK, ids)
            # an app's reply only blamed on its clicker is reported, unless they posted it too
            if all(report_only_reply(m) for m in posted):
                [verdict] = judged(posted[-1], [verdict])
            response = self.respond(author_id, [verdict])
            log.info(
                "VirusTotal flagged %s: member %s (%s) -> %s",
                shown,
                author_id,
                ", ".join(f"message {i}" for i in ids),
                response_action(response),
            )
            await self.apply(posted[-1], [verdict], response)

    async def report_allowed_link(
        self,
        shown: str,
        score: Score,
        messages: list[discord.Message],
        gone: list[PostedLink],
    ) -> None:
        """VirusTotal flags a link (`shown`, defanged) a moderator unbanned: not
        banned again, and each poster only gets a LOW report (bots skipped)."""
        log.info("VirusTotal flagged %s: unbanned by a moderator: reported only", shown)
        await self.report_gone_link_posts(shown, score, gone)
        reason = (
            f"link flagged by VirusTotal {score}, but unbanned by a moderator "
            f"(/links remove): `{shown}`; left up"
        )
        posted = [m for m in messages if not m.author.bot]
        await self.report_link_per_author(shown, posted, reason, "unbanned link")

    async def report_flagged_staff_links(
        self, shown: str, score: Score, messages: list[discord.Message]
    ) -> None:
        """One report-only entry per staff member who posted the flagged link
        (`shown`, defanged)."""
        reason = f"staff link flagged by VirusTotal {score}: `{shown}`"
        await self.report_link_per_author(shown, messages, reason, "staff")

    async def report_link_per_author(
        self, shown: str, messages: list[discord.Message], reason: str, why: str
    ) -> None:
        """A LOW report (`reason`, report only) per author of `messages` that
        posted the flagged link (`shown`, defanged), on their latest message;
        `why` is logged."""
        for author_id, posted in by_author(messages, lambda m: m.author.id).items():
            ids = tuple(sorted({m.id for m in posted}))
            log.info(
                "VirusTotal flagged %s: member %s (%s) -> reported only (%s)",
                shown,
                author_id,
                ", ".join(f"message {i}" for i in ids),
                why,
            )
            await self.report_staff_link(
                posted[-1], Verdict(Severity.LOW, reason, MALICIOUS_LINK, ids)
            )

    async def report_gone_link_posts(
        self, shown: str, score: Score, posts: list[PostedLink]
    ) -> None:
        """A LOW report per poster of the flagged link (`shown`, defanged) whose
        messages are gone or had it edited out: nothing left to delete, no one
        muted."""
        for author_id, posted in by_author(posts, lambda p: p.author_id).items():
            ids = tuple(sorted({p.message_id for p in posted}))
            staff = "staff " if any(p.staff for p in posted) else ""
            reason = (
                f"{staff}link flagged by VirusTotal {score}: `{shown}`; "
                "message(s) already gone or the link edited out"
            )
            log.info(
                "VirusTotal flagged %s: member %s (%s, gone) -> reported only",
                shown,
                author_id,
                ", ".join(f"message {i}" for i in ids),
            )
            await self.report_gone_post(
                posted[-1], Verdict(Severity.LOW, reason, MALICIOUS_LINK, ids)
            )

    async def report_gone_post(self, post: PostedLink, verdict: Verdict) -> None:
        """A LOW report on a deleted message (`post`): its poster, a jump link
        to where it was, no text."""
        guild = self.bot.get_guild(post.guild_id)
        if guild is None:
            log.warning("guild of %s gone; its report dropped", post)
            return
        await self.send_report(
            guild,
            guild.get_member(post.author_id) or PostAuthor(post.author_id),
            [verdict],
            self.plan([verdict]),
            jump_url=post_jump_url(post),
            text=GONE_LINK_MESSAGE,
            message_id=post.message_id,
            problems=[],
        )

    async def ban_flagged_link(self, url: str, score: Score) -> None:
        """Ban `url` VirusTotal flagged: the link only, its whole site when it is
        the site's root (not on shared hosting)."""
        bans = self.link_bans()
        if bans is None:
            log.info("VirusTotal flagged %s: not banned: no banned links", defang_url(url))
            return
        try:
            ban = await bans.add(self.bot.db, url, source="virustotal", score=str(score))
        except Exception:
            log.exception("banning the flagged link %s failed", defang_url(url))
            return
        if ban is None:
            log.info("VirusTotal flagged %s: already banned", defang_url(url))
        else:
            log.info(
                "VirusTotal flagged %s: banned %s (%s)", defang_url(url), ban.label, ban.origin
            )

    async def on_unchecked_links(self, message: discord.Message, unchecked: UncheckedLinks) -> None:
        """Some of the member's new links aren't checked on VirusTotal now: a
        quiet report. Deferred ones (over the member's requests) are checked
        later, the message left up; given-up ones never are (`link_flood`).
        Links given up for being over MESSAGE_LINKS_MAX in the message remove
        it (WARN, as `too_many_links`): which ones are checked is in the
        poster's hands (decoys), so a link left unchecked must not stay up.
        Staff only get the report."""
        verdicts = []
        if unchecked.given_up:
            reason = (
                f"{len(unchecked.given_up)} link(s) never checked on VirusTotal: over "
                f"{MESSAGE_LINKS_MAX} new links in one message (too many to check)"
            )
            severity = Severity.LOW if self.staff_now(message) else Severity.WARN
            verdicts.append(Verdict(severity, reason, LINK_FLOOD, (message.id,)))
        if unchecked.evicted:
            reason = (
                f"{MEMBER_DEFERRED_MAX} of the member's links already wait for VirusTotal: "
                f"their {len(unchecked.evicted)} oldest given up, never checked (a flood of links?)"
            )
            verdicts.append(Verdict(Severity.LOW, reason, LINK_FLOOD, (message.id,)))
        if unchecked.deferred:
            vt = self.bot.config.virustotal
            days = DEFERRED_MAX_AGE.days
            reason = (
                f"{len(unchecked.deferred)} link(s) over the member's VirusTotal requests "
                f"({vt.member_lookups_per_hour} an hour, {vt.member_requests_per_day} a day): "
                f"the rest deferred, checked on VirusTotal later (given up after {days} days)"
            )
            verdicts.append(Verdict(Severity.LOW, reason, UNCHECKED_LINKS, (message.id,)))
        if not verdicts:
            return
        verdicts = judged(message, verdicts)
        await self.apply(message, verdicts, self.respond(message.author.id, verdicts))

    async def links_unchecked(self, message_ids: Iterable[int]) -> set[int]:
        """Those of `message_ids` with a link (or file) still waiting for its
        VirusTotal verdict (`LinkScanner.unchecked`); none with VirusTotal off."""
        if self.link_scanner is None:
            return set()
        return await self.link_scanner.unchecked(message_ids)

    async def drop_link_checks(self, user_id: int) -> dict[str, list[PostedLink]]:
        """A quarantined or banned member's deferred VirusTotal checks stop
        spending the quota (`LinkScanner.drop_member`): their posts no check
        covers any more, by link."""
        if self.link_scanner is None:
            return {}
        return await self.link_scanner.drop_member(user_id)

    async def delete_unchecked_posts(
        self,
        user_id: int,
        dropped: dict[str, list[PostedLink]],
        *,
        deleted: tuple[int, ...] = (),
    ) -> None:
        """Delete quarantined or banned `user_id`'s messages whose links
        `drop_link_checks` left unchecked (more variants of a bad link,
        likely), staff's kept and `deleted` (already deleted) skipped: quietly,
        one #mod-log line naming the links (defanged) instead."""
        unchecked: dict[int, tuple[PostedLink, list[str]]] = {}
        for url, posts in dropped.items():
            for post in posts:
                if not post.staff and post.message_id not in deleted:
                    unchecked.setdefault(post.message_id, (post, []))[1].append(url)
        gone: dict[int, list[str]] = {}
        for message_id, (post, urls) in sorted(unchecked.items()):
            if await self.delete_post(post):
                gone[message_id] = urls
        if not gone:
            return
        links = list(dict.fromkeys(u for urls in gone.values() for u in urls))
        shown = shown_links(links).replace("`", "")
        log.info(
            "deleted %d message(s) of member %s with links no longer checked: %s (%s)",
            len(gone),
            user_id,
            shown,
            ", ".join(f"message {i}" for i in gone),
        )
        line = (
            f"🧹 {len(gone)} message(s) of <@{user_id}> deleted: links VirusTotal "
            f"won't check now they're out: `{shown}`"
        )
        record(
            self.bot,
            "unchecked_links_deleted",
            line,
            user_id=user_id,
            message_ids=sorted(gone),
            links=[defang_url(u) for u in links],
        )

    async def delete_post(self, post: PostedLink) -> bool:
        """Delete the message of `post` (and the link fixer's reposts of it),
        quietly; whether it was there to delete."""
        targets = [(post.message_id, post.channel_id)]
        targets += await linkfix_store.posts_for(self.bot.db, [post.message_id])
        return post.message_id in await self.delete_targets(post, targets)

    async def delete_fixer_copies(self, post: PostedLink) -> None:
        """Delete the link fixer's copies (repost, reply) of `post`, quietly."""
        await self.delete_targets(
            post, await linkfix_store.posts_for(self.bot.db, [post.message_id])
        )

    async def delete_targets(self, post: PostedLink, targets: list[tuple[int, int]]) -> set[int]:
        """Delete `targets` (message id, channel id) of `post`'s guild,
        quietly; the ids deleted (not already gone)."""
        deleted: set[int] = set()
        for message_id, channel_id in targets:
            channel = await self.post_channel(replace(post, channel_id=channel_id))
            if hasattr(channel, "get_partial_message") and await self.delete_one(
                channel, message_id, quiet=True
            ):
                deleted.add(message_id)
        return deleted

    def on_virustotal_quota_spent(self, spent: SpentQuota) -> None:
        resets = spent.resets.isoformat()
        line = (
            f"⚠️ VirusTotal {spent.period} quota ({spent.limit} requests) spent: "
            f"link checks deferred until {resets} 00:00 UTC"
        )
        record(
            self.bot,
            "virustotal_quota",
            line,
            period=spent.period,
            limit=spent.limit,
            resets=resets,
        )

    def on_virustotal_given_up(self, given_up: dict[str, list[PostedLink]], why: str) -> None:
        """VirusTotal checks given up for good (`why`): their messages stay up,
        never checked, so one #mod-log line per batch names the links
        (defanged) and jumps to the messages for a moderator to look at."""
        posts = list({p.message_id: p for ps in given_up.values() for p in ps}.values())
        shown = shown_links(given_up).replace("`", "")
        jumps = [post_jump_url(p) for p in posts[:LINKS_SHOWN]]
        if len(posts) > LINKS_SHOWN:
            jumps.append(f"+{len(posts) - LINKS_SHOWN} more")
        line = (
            f"⚠️ VirusTotal gave up on {len(given_up)} link(s), never checked ({why}): "
            f"`{shown}`; {len(posts)} message(s) left up: {', '.join(jumps)}"
        )
        record(
            self.bot,
            "virustotal_given_up",
            line,
            reason=why,
            links=[defang_url(u) for u in given_up],
            message_ids=[p.message_id for p in posts],
            user_ids=sorted({p.author_id for p in posts}),
        )

    def on_virustotal_key_refused(self, status: int) -> None:
        """VirusTotal refuses the API key: no link gets a verdict until it is
        fixed (each check retried, then given up), so #mod-log hears it once."""
        line = (
            f"⚠️ VirusTotal refused the API key (HTTP {status}): links aren't checked "
            "until `[virustotal] api_key` is fixed"
        )
        record(self.bot, "virustotal_key", line, status=status)
