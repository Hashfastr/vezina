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
# a stored GIF that was copied from a link and never reviewed as bytes (see
# cogs.team_gifs.review_step): approving keeps it, denying resets the default
REVIEW = "review"

APPROVE_EMOJI = "✅"
DENY_EMOJI = "❌"
DECISIONS = {APPROVE_EMOJI: APPROVED, DENY_EMOJI: DENIED}

MEDIA_EXTENSIONS = (".gif", ".mp4", ".webp", ".png")
# GIF *pages* (what Discord's GIF picker shares) on these sites, not files: refused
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
NOT_A_FILE = (
    "That's a GIF page, not the file. Upload the GIF instead, or link the file itself "
    "(a link ending in .gif, .mp4, .webp or .png)."
)


def event_label(event_key: str) -> str:
    return EVENT_LABELS.get(event_key, event_key)


def validate_gif_url(url: str) -> str | None:
    """An error message for an unusable GIF link, else None.

    Any https link passes except a Klipy/Tenor/Giphy page: whether it really
    is a media file is decided by its contents once downloaded (convert).
    """
    if not url or len(url) > MAX_URL_LENGTH or any(c.isspace() for c in url):
        return INVALID
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        _ = parsed.port  # raises ValueError when out of range
        host.encode("idna")  # an empty or overlong label can't be looked up
    except ValueError:  # UnicodeError included
        return INVALID
    if parsed.scheme.lower() != "https":
        return NOT_HTTPS
    if not host:
        return INVALID
    if is_gif_page(url):
        return NOT_A_FILE
    return None


def is_gif_page(url: str) -> bool:
    """A Klipy/Tenor/Giphy page link (not a direct media file)."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
    except ValueError:
        return False
    return host in PAGE_HOSTS and not parsed.path.lower().endswith(MEDIA_EXTENSIONS)


def decision_for(emoji: str) -> str | None:
    """APPROVED / DENIED for the approval reactions, else None."""
    return DECISIONS.get(emoji)
