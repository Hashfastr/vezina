"""SECURITY detectors: signs of a hacked account or of malware. Pure.

A SECURITY verdict quarantines the member (vezina.moderation.actions): muted
until a moderator acts, messages deleted, evidence kept, moderators pinged.

- `channel_hop`: many messages in many channels within seconds, any content
  (a hijacked account spraying the server). A thread is its own channel.
- `executable_attachment` (detectors.py): a file named like a program.
- `archive_attachment`: a file named like an archive.
- `disguised_file`: a file whose bytes are a program or archive its name hides
  (vezina.moderation.filetypes; the cog sniffs each attachment's first bytes).
- `dangerous_link`: a link whose path (never the host: ".com" is a TLD and a
  program) ends in a program or archive extension. A few extensions that are
  routinely part of ordinary web paths are ignored in links (LINK_IGNORED):
  GitHub repos are named "Chart.js", archive.org paths end in "nhl.com".
- `phishing_domain` (detectors.py): a link to a listed scam domain.
- `discord_lookalike` (impersonation.py): a link pretending to be Discord's
  (discord.gg.xyz.cc, dlscord.com, discord-nitro.com).
- `malicious_link` (the cog, from vezina.moderation.virustotal): a link enough
  VirusTotal engines flag, found in the background after the message is up.
- `banned_link` (vezina.moderation.linkbans): a link VirusTotal flagged before
  or a moderator banned, caught on post (no VirusTotal lookup).
"""

from __future__ import annotations

import re
from urllib.parse import unquote

from vezina.moderation.detectors import (
    MessageInfo,
    Severity,
    UserHistory,
    Verdict,
    has_link,
)
from vezina.moderation.evidence import defang
from vezina.moderation.filetypes import (
    ARCHIVE_EXTENSIONS,
    EXECUTABLE_EXTENSIONS,
    dangerous_kind,
    last_extension,
)

LINK_IGNORED = frozenset({".js", ".com", ".app", ".url"})
_URL_STOP = r"\s<>()\[\]{}\"'`|\\^"
_SCHEME_URL = re.compile(rf"https?://[^{_URL_STOP}]+", re.IGNORECASE)
_EMBEDDED_URL = re.compile(r"https?://", re.IGNORECASE)
_TOKEN_SPLIT = re.compile(rf"[{_URL_STOP}]+")
_TRAILING = ".,;:!?*_~"
_QUERY_OR_FRAGMENT = re.compile(r"[?#]")
MAX_DECODES = 3


def extract_urls(text: str) -> list[str]:
    """Every link in `text`, in order, once: scheme URLs, then www. hosts and
    bare domains with a path (discord.gg/x), trailing punctuation dropped."""
    urls: list[str] = []

    def take(match: re.Match[str]) -> str:
        urls.append(match.group())
        return " "

    rest = _SCHEME_URL.sub(take, text)
    urls += [t for t in _TOKEN_SPLIT.split(rest) if t and has_link(t)]
    return list(dict.fromkeys(u.rstrip(_TRAILING) for u in urls if u.rstrip(_TRAILING)))


def link_file_name(url: str) -> str:
    """The last path segment of `url`, percent-decoded, without query or
    fragment; "" when the URL has no path or ends in "/". A URL inside the path
    (web.archive.org/web/2020/https://nhl.com) is judged by its own path."""
    match = _EMBEDDED_URL.match(url)
    rest = url[match.end() :] if match else url
    rest = _QUERY_OR_FRAGMENT.split(rest, maxsplit=1)[0]
    if "/" not in rest:
        return ""
    path = rest.split("/", 1)[1]
    for _ in range(MAX_DECODES):  # "%252e" is "." encoded twice
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    if inner := _EMBEDDED_URL.search(path):
        return link_file_name(path[inner.start() :])
    return path.rsplit("/", 1)[-1]


def _verdict(name: str, reason: str, ids: list[int]) -> Verdict:
    return Verdict(Severity.SECURITY, reason, name, tuple(ids))


class ChannelHopDetector:
    """`messages` messages in `channels` different channels within the window.
    With `ignore_game_channels`, messages in game channels don't count toward
    either number (a goal sets off posts everywhere at once), but are deleted
    with the rest once the others trip it."""

    name = "channel_hop"

    def __init__(
        self,
        messages: int,
        channels: int,
        window_seconds: int,
        *,
        ignore_game_channels: bool = False,
    ):
        self.messages = messages
        self.channels = channels
        self.window_seconds = window_seconds
        self.ignore_game_channels = ignore_game_channels

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        recent = history.recent(msg.author_id, self.window_seconds, msg.created_at)
        if msg not in recent:
            recent.append(msg)
        counted = [m for m in recent if not (self.ignore_game_channels and m.in_game_channel)]
        channel_count = len({m.channel_id for m in counted})
        if len(counted) < self.messages or channel_count < self.channels:
            return None
        reason = (
            f"{len(counted)} messages in {channel_count} channels within {self.window_seconds}s"
        )
        return _verdict(self.name, reason, sorted({m.message_id for m in recent}))


class ArchiveAttachmentDetector:
    name = "archive_attachment"

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        for filename in msg.attachment_filenames:
            ext = last_extension(filename)
            if ext in ARCHIVE_EXTENSIONS and ext not in EXECUTABLE_EXTENSIONS:
                return _verdict(self.name, f"archive attachment: {filename!r}", [msg.message_id])
        return None


class DisguisedFileDetector:
    """The sniffed kind (MessageInfo.attachment_kinds) is a program or archive
    that the file's name doesn't admit to."""

    name = "disguised_file"

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        for filename, kind in zip(msg.attachment_filenames, msg.attachment_kinds, strict=False):
            if what := dangerous_kind(kind, filename):
                reason = f"{filename!r} is really a {what} ({kind})"
                return _verdict(self.name, reason, [msg.message_id])
        return None


class DangerousLinkDetector:
    name = "dangerous_link"

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        for url in extract_urls(msg.content):
            ext = last_extension(link_file_name(url))
            if ext in LINK_IGNORED:
                continue
            if ext in EXECUTABLE_EXTENSIONS or ext in ARCHIVE_EXTENSIONS:
                reason = f"link to a {ext} file: `{defang(url)[:200]}`"  # code: never a live link
                return _verdict(self.name, reason, [msg.message_id])
        return None
