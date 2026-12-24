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
  program) ends in a program or archive extension; SECURITY clickable, HIGH
  quoted (in code or defanged) or named without a scheme. A few extensions that are
  routinely part of ordinary web paths are ignored in links (LINK_IGNORED):
  GitHub repos are named "Chart.js", archive.org paths end in "nhl.com".
- `phishing_domain` (detectors.py): a link to a listed scam domain.
- `discord_lookalike` (impersonation.py): a link pretending to be Discord's
  (discord.gg.xyz.cc, dlscord.com, discord-nitro.com).
- `malicious_link` (the cog, from vezina.moderation.virustotal): a link enough
  VirusTotal engines flag, found in the background after the message is up.
- `banned_link` (vezina.moderation.linkbans): a link VirusTotal flagged before
  or a moderator banned, caught on post (no VirusTotal lookup).
- `too_many_links` (WARN, not SECURITY): more links than the checks read
  (unmask.MAX_URLS in a message, virustotal.NESTED_MAX links or NESTED_DEPTH
  layers in one link), so decoys can't push a bad link past the caps unchecked.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import unquote

from vezina.moderation.clickable import clickable_text, clickable_urls
from vezina.moderation.detectors import MessageInfo, Severity, UserHistory, Verdict
from vezina.moderation.filetypes import (
    ARCHIVE_EXTENSIONS,
    EXECUTABLE_EXTENSIONS,
    dangerous_kind,
    last_extension,
)
from vezina.moderation.unmask import MAX_URLS, extract_urls, too_many_urls
from vezina.moderation.virustotal import nests_too_many
from vezina.services.defang import defang_url

LINK_IGNORED = frozenset({".js", ".com", ".app", ".url"})
_EMBEDDED_URL = re.compile(r"https?://", re.IGNORECASE)
_QUERY_OR_FRAGMENT = re.compile(r"[?#]")
MAX_DECODES = 3


def link_file_name(url: str) -> str:
    """The last path segment of `url` (as `unmask.extract_urls` writes it),
    percent-decoded, without query or fragment; "" when the URL has no path or
    ends in "/". A URL inside the path (web.archive.org/web/2020/https://nhl.com)
    is judged by its own path."""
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


def dangerous_link(urls: Iterable[str]) -> tuple[str, str] | None:
    """(url, extension) of the first of `urls` to a program or archive."""
    for url in urls:
        ext = last_extension(link_file_name(url))
        if ext in LINK_IGNORED:
            continue
        if ext in EXECUTABLE_EXTENSIONS or ext in ARCHIVE_EXTENSIONS:
            return url, ext
    return None


class DangerousLinkDetector:
    """A link to a program or archive: SECURITY when it can be clicked
    (vezina.moderation.clickable), as a hacked account spreading malware posts
    these. Only quoted (in code or defanged) or named without a scheme
    ("x.example/setup.msi", which Discord doesn't link): HIGH."""

    name = "dangerous_link"

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        found = dangerous_link(extract_urls(msg.content))
        if found is None and "\\" not in msg.content:  # a link's escapes read: clickable_urls
            return None
        if (clickable := dangerous_link(clickable_urls(msg.content))) is not None:
            url, ext = clickable
            # in code: never a live link
            reason = f"link to a {ext} file: `{defang_url(url)[:200]}`"
            return _verdict(self.name, reason, [msg.message_id])
        if found is None:
            return None
        if dangerous_link(extract_urls(clickable_text(msg.content))) is not None:
            how = "named, not a clickable link"
        else:
            how = "quoted: in code or defanged"
        url, ext = found
        reason = f"link to a {ext} file ({how}): `{defang_url(url)[:200]}`"
        return Verdict(Severity.HIGH, reason, self.name, (msg.message_id,))


class TooManyLinksDetector:
    """More links than the link checks read: over MAX_URLS in the message as
    written or as clickable (`clickable_text` reads an escaped link both ways,
    so that reading can hold twice as many: `unmask.too_many_urls`), or a link
    carrying one `nested_urls` doesn't read (past NESTED_MAX links or
    NESTED_DEPTH layers: `virustotal.nests_too_many`). Links past a cap would
    go unchecked by VirusTotal and by every link detector, so decoys could hide
    a bad one after them. WARN: the message goes; no real message has that many."""

    name = "too_many_links"

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        clickable = clickable_text(msg.content)
        urls = dict.fromkeys([*extract_urls(msg.content), *extract_urls(clickable)])
        if too_many_urls(msg.content) or too_many_urls(clickable):
            reason = f"more than {MAX_URLS} links in one message"
        elif url := next((u for u in urls if nests_too_many(u)), None):
            reason = f"a link carrying more links than are read: `{defang_url(url)[:200]}`"
        else:
            return None
        reason += " (too many to check)"
        return Verdict(Severity.WARN, reason, self.name, (msg.message_id,))
