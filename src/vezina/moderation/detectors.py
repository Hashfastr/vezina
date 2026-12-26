"""Moderation detectors: pure functions over messages, no Discord imports.

The moderation cog converts each Discord message to a `MessageInfo`, calls
`evaluate`, and acts on the returned `Verdict`s:
  SECURITY -> quarantine: mute until a moderator acts, delete `message_ids`
              (files and links kept for moderators, defanged), urgent ping
  HIGH     -> timeout the author, delete `message_ids`, ping moderators
  WARN     -> delete `message_ids`, warn the member, report (no ping)
  LOW      -> quiet report to moderators

Any object with a `name` and a `check(msg, history)` method is a `Detector`,
so new detectors (e.g. a local-LLM sentiment check) plug in without changes.
"""

from __future__ import annotations

import math
import re
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from enum import IntEnum
from functools import lru_cache
from typing import Protocol

from vezina.config import ModerationConfig
from vezina.moderation.clickable import clickable_hostnames, clickable_text
from vezina.moderation.filetypes import EXECUTABLE_EXTENSIONS, extensions
from vezina.moderation.unmask import extract_hostnames
from vezina.moderation.wordlists import Wordlists, WordMatcher, normalize

SPAM_LOW_FRACTION = 0.6
SIMILARITY_THRESHOLD = 0.9
# SequenceMatcher is quadratic in the text length; spam copies agree from the
# start, so the leading text is enough to compare.
SIMILARITY_CHARS = 500
HISTORY_SECONDS = 300
HISTORY_PER_USER = 50


class Severity(IntEnum):
    LOW = 1
    WARN = 2
    HIGH = 3
    SECURITY = 4


@dataclass(frozen=True)
class MessageInfo:
    message_id: int
    author_id: int
    channel_id: int
    content: str
    attachment_filenames: tuple[str, ...]
    created_at: datetime
    account_created_at: datetime
    # what each attachment really is, sniffed from its bytes by the cog
    # (vezina.moderation.filetypes), "" when not checked or not recognised
    attachment_kinds: tuple[str, ...] = ()
    # posted in a game channel or a thread of one (channel_hop may skip these)
    in_game_channel: bool = False


@dataclass(frozen=True)
class Verdict:
    severity: Severity
    reason: str
    detector: str
    message_ids: tuple[int, ...]


class UserHistory:
    """Recent messages per author, pruned by age and capped in length."""

    def __init__(self, max_age_seconds: int = HISTORY_SECONDS, per_user: int = HISTORY_PER_USER):
        self._max_age = timedelta(seconds=max_age_seconds)
        self._per_user = per_user
        self._by_author: dict[int, deque[MessageInfo]] = {}

    def add(self, msg: MessageInfo) -> None:
        messages = self._by_author.setdefault(msg.author_id, deque(maxlen=self._per_user))
        messages.append(msg)
        self._prune_author(msg.author_id, msg.created_at)

    def recent(self, author_id: int, window_seconds: float, now: datetime) -> list[MessageInfo]:
        """Messages by `author_id` created within `window_seconds` before `now`."""
        cutoff = now - timedelta(seconds=window_seconds)
        return [m for m in self._by_author.get(author_id, ()) if cutoff <= m.created_at <= now]

    def prune(self, now: datetime) -> None:
        """Drop expired messages for every author; call periodically to free memory."""
        for author_id in list(self._by_author):
            self._prune_author(author_id, now)

    def _prune_author(self, author_id: int, now: datetime) -> None:
        messages = self._by_author[author_id]
        while messages and messages[0].created_at < now - self._max_age:
            messages.popleft()
        if not messages:
            del self._by_author[author_id]


class Detector(Protocol):
    name: str

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None: ...


def _verdict(detector: Detector, severity: Severity, reason: str, ids: Iterable[int]) -> Verdict:
    return Verdict(severity, reason, detector.name, tuple(ids))


class _WordDetector:
    name: str
    severity: Severity
    label: str

    def __init__(self, terms: frozenset[str]):
        self._matcher = WordMatcher(terms)

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        term = self._matcher.find(msg.content)
        if term is None:
            return None
        return _verdict(self, self.severity, f"{self.label}: {term!r}", [msg.message_id])


class SevereWordDetector(_WordDetector):
    name = "severe_word"
    severity = Severity.HIGH
    label = "severe slur"


class ReportWordDetector(_WordDetector):
    name = "report_word"
    severity = Severity.LOW
    label = "report-list term"


class PG13WordDetector(_WordDetector):
    """Slurs and language beyond PG-13: slurs.txt, nsfw.txt, /wordlist add."""

    name = "pg13_word"
    severity = Severity.WARN
    label = "beyond PG-13"


class ExcessCussingDetector:
    """Mild swearing is fine, a pile of it in one message is not: `threshold` or
    more profanity.txt occurrences (repeats count). A threshold below 1 disables it."""

    name = "excess_cussing"

    def __init__(self, terms: frozenset[str], threshold: int):
        self.matcher = WordMatcher(terms)  # the swear jar counts with it too
        self.threshold = threshold

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        if self.threshold < 1:
            return None
        count = self.matcher.count(msg.content)
        if count < self.threshold:
            return None
        return _verdict(self, Severity.WARN, f"{count} swear words", [msg.message_id])


BURST_MIN_TEXT = 15  # normalized chars; shorter chatter ("GOAL", "gg") isn't a burst
_PINGS = re.compile(r"@everyone|@here|<@[!&]?\d+>")


@lru_cache(maxsize=1024)  # each history message is compared again on every new one
def _signature(msg: MessageInfo) -> str:
    """Content used to compare messages for cross-channel duplicates, or "" when
    the message can't be told apart from normal fan chatter: short text without a
    link or ping ("GOAL" in four game channels), or attachments alone (screenshots
    are all called image.png). Those are left to the spam-rate detector."""
    text = normalize(msg.content)
    if len(text) >= BURST_MIN_TEXT or has_link(msg.content) or _PINGS.search(msg.content):
        return text
    return ""


def _similar(a: str, b: str) -> bool:
    if a == b:
        return True
    matcher = SequenceMatcher(None, a[:SIMILARITY_CHARS], b[:SIMILARITY_CHARS])
    # cheap upper bounds first; ratio() only for plausible matches
    return (
        matcher.real_quick_ratio() >= SIMILARITY_THRESHOLD
        and matcher.quick_ratio() >= SIMILARITY_THRESHOLD
        and matcher.ratio() >= SIMILARITY_THRESHOLD
    )


class CrossChannelBurstDetector:
    """Near-identical messages in many channels quickly: a hacked-account pattern."""

    name = "cross_channel_burst"

    def __init__(self, channels: int, window_seconds: int):
        self.channels = channels
        self.window_seconds = window_seconds

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        signature = _signature(msg)
        if not signature:
            return None
        recent = history.recent(msg.author_id, self.window_seconds, msg.created_at)
        matches = [m for m in recent if _similar(_signature(m), signature)]
        if msg not in matches:
            matches.append(msg)
        channel_count = len({m.channel_id for m in matches})
        if channel_count < self.channels:
            return None
        reason = f"same message in {channel_count} channels within {self.window_seconds}s"
        return _verdict(self, Severity.HIGH, reason, sorted({m.message_id for m in matches}))


class ExecutableAttachmentDetector:
    name = "executable_attachment"

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        for filename in msg.attachment_filenames:
            suffixes = extensions(filename)
            if suffixes and suffixes[-1] in EXECUTABLE_EXTENSIONS:
                kind = "disguised executable" if len(suffixes) > 1 else "executable"
                return _verdict(
                    self, Severity.SECURITY, f"{kind} attachment: {filename!r}", [msg.message_id]
                )
        return None


# Hostnames come from vezina.moderation.unmask.extract_hostnames (deobfuscated,
# each in its Unicode, punycode and confusable-folded forms). Linear-time
# pieces only: a single regex scanning bare domains across the whole message
# backtracks quadratically on input like "a.a.a.…" (4000 chars froze the event
# loop for ~0.4 s), so text is cut into tokens and each is checked with
# anchored patterns.
_HOST_CHAR = re.compile(r"[a-z0-9.-]")
_WORD_START = re.compile(r"(?:^|-)[a-z0-9]")  # where a regex \b could start a domain
_SCHEME_OR_WWW = re.compile(r"https?://|(?<![a-z0-9_])www\.", re.IGNORECASE)


def domain_matches(host: str, domains: frozenset[str]) -> str | None:
    """Return the listed domain that `host` equals or is a subdomain of."""
    labels = host.split(".")
    for i in range(len(labels) - 1):
        candidate = ".".join(labels[i:])
        if candidate in domains:
            return candidate
    return None


class PhishingDomainDetector:
    """A link to a listed scam domain: SECURITY (quarantined until a moderator
    acts) when it can be clicked (vezina.moderation.clickable; a redirect's
    target in its query too), as a phished or hacked account posts these. Only
    quoted (in code or defanged: a member warning others) or named without a
    scheme ("evil.com is a scam"): HIGH."""

    name = "phishing_domain"

    def __init__(self, domains: frozenset[str]):
        self.domains = domains

    def _matches(self, hosts: frozenset[str]) -> list[str]:
        return sorted({d for h in hosts if (d := domain_matches(h, self.domains))})

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        matches = self._matches(extract_hostnames(msg.content))
        if not matches:
            return None
        if clickable := self._matches(clickable_hostnames(msg.content)):
            reason = f"phishing domain: {clickable[0]}"
            return _verdict(self, Severity.SECURITY, reason, [msg.message_id])
        if self._matches(extract_hostnames(clickable_text(msg.content))):
            how = "named, not a clickable link"
        else:
            how = "quoted: in code or defanged"
        reason = f"phishing domain ({how}): {matches[0]}"
        return _verdict(self, Severity.HIGH, reason, [msg.message_id])


class SpamRateDetector:
    """Too many messages in a short window: HIGH at the limit, LOW when approaching it."""

    name = "spam_rate"

    def __init__(self, messages: int, window_seconds: int):
        self.high = messages
        self.low = max(2, math.ceil(messages * SPAM_LOW_FRACTION))
        self.window_seconds = window_seconds

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        recent = history.recent(msg.author_id, self.window_seconds, msg.created_at)
        ids = {m.message_id for m in recent} | {msg.message_id}
        reason = f"{len(ids)} messages in {self.window_seconds}s"
        if len(ids) >= self.high:
            return _verdict(self, Severity.HIGH, reason, sorted(ids))
        if len(ids) >= self.low:
            return _verdict(self, Severity.LOW, reason, [msg.message_id])
        return None


def _domain_with_path(chunk: str) -> bool:
    """`chunk` (no whitespace) has label(.label)+ right before a "/" and something after it."""
    for i, ch in enumerate(chunk):
        if ch != "/" or i + 1 >= len(chunk):
            continue
        start = i
        while start > 0 and _HOST_CHAR.fullmatch(chunk[start - 1]):
            start -= 1
        labels = chunk[start:i].split(".")
        # trailing non-empty labels; the domain must start on a letter/digit
        for tail, label in enumerate(reversed(labels), start=1):
            if not label:
                break
            if tail >= 2 and _WORD_START.search(label):
                return True
    return False


def has_link(text: str) -> bool:
    """True for scheme URLs, www. hosts, or bare domains with a path (discord.gg/x)."""
    if _SCHEME_OR_WWW.search(text):
        return True
    return any(_domain_with_path(chunk) for chunk in text.casefold().split() if "/" in chunk)


class NewAccountLinkDetector:
    name = "new_account_link"

    def __init__(self, new_account_days: int):
        self.max_age = timedelta(days=new_account_days)

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        age = msg.created_at - msg.account_created_at
        if age >= self.max_age or not has_link(msg.content):
            return None
        reason = f"link from account {age.days} day(s) old"
        return _verdict(self, Severity.LOW, reason, [msg.message_id])


def build_detectors(config: ModerationConfig, wordlists: Wordlists) -> list[Detector]:
    """The standard detector set, configured from `[moderation]` and the data files."""
    from vezina.moderation import security  # it imports this module
    from vezina.moderation.impersonation import DiscordLookalikeDetector  # imports this module
    from vezina.moderation.piracy import PiracyLinkDetector  # imports this module
    from vezina.moderation.vertical import VerticalSpamDetector

    removed = wordlists.custom_remove
    return [
        security.ChannelHopDetector(
            config.hop_messages,
            config.hop_channels,
            config.hop_window_seconds,
            ignore_game_channels=config.hop_ignore_game_channels,
        ),
        security.ArchiveAttachmentDetector(),
        security.DisguisedFileDetector(),
        security.DangerousLinkDetector(),
        security.TooManyLinksDetector(),
        SevereWordDetector(wordlists.severe - removed),
        ReportWordDetector(wordlists.report - removed),
        PG13WordDetector(wordlists.pg13),
        ExcessCussingDetector(wordlists.counted_profanity, config.excess_cussing),
        CrossChannelBurstDetector(config.burst_channels, config.burst_window_seconds),
        ExecutableAttachmentDetector(),
        PhishingDomainDetector(wordlists.phishing_domains),
        DiscordLookalikeDetector(config.discord_lookalike_allow),
        SpamRateDetector(config.spam_messages, config.spam_window_seconds),
        NewAccountLinkDetector(config.new_account_days),
        PiracyLinkDetector(wordlists.piracy_domains),
        VerticalSpamDetector(config.vertical_blank_lines, config.vertical_short_lines),
    ]


# Detectors that judge one message's content alone (no history): the ones worth
# re-running when a message is edited.
CONTENT_DETECTORS = frozenset(
    {"severe_word", "report_word", "executable_attachment", "phishing_domain", "new_account_link"}
    | {"pg13_word", "excess_cussing"}
    | {"piracy_link", "vertical_spam"}
    | {"archive_attachment", "disguised_file", "dangerous_link", "too_many_links"}
    | {"banned_link"}  # vezina.moderation.linkbans
    | {"discord_lookalike"}  # vezina.moderation.impersonation
)


def evaluate_edit(detectors: Iterable[Detector], msg: MessageInfo) -> list[Verdict]:
    """Verdicts for an edited message: content detectors only, history untouched
    (an edit is not a new message for rate or burst purposes)."""
    empty = UserHistory()
    verdicts = [
        v
        for d in detectors
        if d.name in CONTENT_DETECTORS and (v := d.check(msg, empty)) is not None
    ]
    return sorted(verdicts, key=lambda v: v.severity, reverse=True)


def evaluate(
    detectors: Iterable[Detector], msg: MessageInfo, history: UserHistory
) -> list[Verdict]:
    """Record `msg` in `history`, run every detector, return verdicts HIGH first."""
    history.add(msg)
    verdicts = [v for d in detectors if (v := d.check(msg, history)) is not None]
    return sorted(verdicts, key=lambda v: v.severity, reverse=True)
