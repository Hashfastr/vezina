"""Pure rules for team GIF proposals: URL validation, statuses, reactions.

A proposal starts PENDING and moves exactly once to APPROVED, DENIED,
SUPERSEDED (a newer proposal for the same team and event) or FAILED (the
approval message could not be posted).
"""

from __future__ import annotations

from urllib.parse import urlparse

from vezina.games import events

PENDING = "pending"
APPROVED = "approved"
DENIED = "denied"
SUPERSEDED = "superseded"
FAILED = "failed"

SET = "set"  # proposal kinds: a new GIF, or back to the default
RESET = "reset"

APPROVE_EMOJI = "✅"
DENY_EMOJI = "❌"
DECISIONS = {APPROVE_EMOJI: APPROVED, DENY_EMOJI: DENIED}

MEDIA_EXTENSIONS = (".gif", ".gifv", ".mp4", ".webp")
MEDIA_HOSTS = frozenset(
    {
        "tenor.com",
        "media.tenor.com",
        "giphy.com",
        "media.giphy.com",
        "i.imgur.com",
        "klipy.com",
        "static.klipy.com",
    }
)
# GIF *pages* (what Discord's GIF picker shares), not files: the file is read from
# Discord's own preview of the link (klipy.com pages also block bots outright)
PAGE_HOSTS = frozenset({"tenor.com", "giphy.com", "klipy.com"})
MAX_URL_LENGTH = 500

EVENT_LABELS = {
    events.GOAL: "Goal",
    events.POWERPLAY: "Power play",
    events.PERIOD_START: "Period start",
    events.PERIOD_END: "Period end",
    events.WIN: "Win",
}

INVALID = "That doesn't look like a valid link."
NOT_HTTPS = "The link must start with https://."
NOT_MEDIA = (
    "The link must be a .gif, .gifv, .mp4 or .webp file, or a Klipy, Tenor, Giphy or Imgur link."
)


def event_label(event_key: str) -> str:
    return EVENT_LABELS.get(event_key, event_key)


def validate_gif_url(url: str) -> str | None:
    """An error message for an unusable GIF link, else None.

    Accepts https links whose path ends in a media extension, or any https
    link on a known GIF host.
    """
    if not url or len(url) > MAX_URL_LENGTH or any(c.isspace() for c in url):
        return INVALID
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return INVALID
    if parsed.scheme.lower() != "https":
        return NOT_HTTPS
    if not host:
        return INVALID
    if host.removeprefix("www.") in MEDIA_HOSTS:
        return None
    if parsed.path.lower().endswith(MEDIA_EXTENSIONS):
        return None
    return NOT_MEDIA


def is_gif_page(url: str) -> bool:
    """A Klipy/Tenor/Giphy page link (not a direct media file), resolved through
    Discord's link preview."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
    except ValueError:
        return False
    return host in PAGE_HOSTS and not parsed.path.lower().endswith(MEDIA_EXTENSIONS)


def decision_for(emoji: str) -> str | None:
    """APPROVED / DENIED for the approval reactions, else None."""
    return DECISIONS.get(emoji)
