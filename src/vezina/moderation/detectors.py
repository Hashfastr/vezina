"""Moderation detectors: pure functions over messages, no Discord imports.

The moderation cog converts each Discord message to a `MessageInfo`, calls
`evaluate`, and acts on the returned `Verdict`s:
  HIGH -> timeout the author, delete `message_ids`, ping moderators
  LOW  -> quiet report to moderators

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
from typing import Protocol

from vezina.config import ModerationConfig
from vezina.moderation.wordlists import Wordlists, WordMatcher, normalize

# fmt: off
EXECUTABLE_EXTENSIONS = frozenset({
    ".exe", ".scr", ".bat", ".cmd", ".com", ".msi", ".apk", ".jar",
    ".ps1", ".vbs", ".js", ".hta", ".dll", ".lnk", ".iso",
})
# fmt: on
SPAM_LOW_FRACTION = 0.6
SIMILARITY_THRESHOLD = 0.9
HISTORY_SECONDS = 300
HISTORY_PER_USER = 50


class Severity(IntEnum):
    LOW = 1
    HIGH = 2


@dataclass(frozen=True)
class MessageInfo:
    message_id: int
    author_id: int
    channel_id: int
    content: str
    attachment_filenames: tuple[str, ...]
    created_at: datetime
    account_created_at: datetime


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


def _signature(msg: MessageInfo) -> str:
    """Content used to compare messages for cross-channel duplicates."""
    files = " ".join(sorted(f.casefold() for f in msg.attachment_filenames))
    return f"{normalize(msg.content)} {files}".strip()


def _similar(a: str, b: str) -> bool:
    return a == b or SequenceMatcher(None, a, b).ratio() >= SIMILARITY_THRESHOLD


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


def _extensions(filename: str) -> list[str]:
    """All dotted suffixes, lowercased, ignoring trailing dots/spaces Windows drops."""
    name = filename.casefold().strip().rstrip(". ")
    return ["." + part for part in name.split(".")[1:]]


class ExecutableAttachmentDetector:
    name = "executable_attachment"

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        for filename in msg.attachment_filenames:
            extensions = _extensions(filename)
            if extensions and extensions[-1] in EXECUTABLE_EXTENSIONS:
                kind = "disguised executable" if len(extensions) > 1 else "executable"
                return _verdict(
                    self, Severity.HIGH, f"{kind} attachment: {filename!r}", [msg.message_id]
                )
        return None


_URL_HOST = re.compile(r"https?://(?:[^\s/@<>()\[\]]*@)?([^\s/:?#<>()\[\]]+)", re.IGNORECASE)
_BARE_HOST = re.compile(r"\b((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9])\b")
_LINK = re.compile(r"https?://|\bwww\.|\b[a-z0-9-]+(?:\.[a-z0-9-]+)+/\S", re.IGNORECASE)


def extract_hostnames(text: str) -> set[str]:
    """Hostnames in URLs, markdown links and bare domains, lowercased."""
    lowered = text.casefold()
    hosts = {h.strip(".") for h in _URL_HOST.findall(lowered)}
    hosts.update(h.strip(".") for h in _BARE_HOST.findall(lowered))
    return {h for h in hosts if "." in h}


def domain_matches(host: str, domains: frozenset[str]) -> str | None:
    """Return the listed domain that `host` equals or is a subdomain of."""
    labels = host.split(".")
    for i in range(len(labels) - 1):
        candidate = ".".join(labels[i:])
        if candidate in domains:
            return candidate
    return None


class PhishingDomainDetector:
    name = "phishing_domain"

    def __init__(self, domains: frozenset[str]):
        self.domains = domains

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        for host in sorted(extract_hostnames(msg.content)):
            if domain := domain_matches(host, self.domains):
                return _verdict(self, Severity.HIGH, f"phishing domain: {domain}", [msg.message_id])
        return None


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


def has_link(text: str) -> bool:
    """True for scheme URLs, www. hosts, or bare domains with a path (discord.gg/x)."""
    return bool(_LINK.search(text))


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
    return [
        SevereWordDetector(wordlists.severe),
        ReportWordDetector(wordlists.report),
        CrossChannelBurstDetector(config.burst_channels, config.burst_window_seconds),
        ExecutableAttachmentDetector(),
        PhishingDomainDetector(wordlists.phishing_domains),
        SpamRateDetector(config.spam_messages, config.spam_window_seconds),
        NewAccountLinkDetector(config.new_account_days),
    ]


def evaluate(
    detectors: Iterable[Detector], msg: MessageInfo, history: UserHistory
) -> list[Verdict]:
    """Record `msg` in `history`, run every detector, return verdicts HIGH first."""
    history.add(msg)
    verdicts = [v for d in detectors if (v := d.check(msg, history)) is not None]
    return sorted(verdicts, key=lambda v: v.severity, reverse=True)
