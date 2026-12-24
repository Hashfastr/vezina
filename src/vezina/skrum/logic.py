"""Pure decisions for /skrum: which messages move, what each repost says, and
the notices posted on both sides. The Discord side lives in vezina.cogs.skrum.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from vezina.services.text import MESSAGE_MAX, clip
from vezina.services.webhooks import member_webhook_name

WINDOW = timedelta(minutes=5)
DEFAULT_MUTE_MINUTES = 15
MAX_MUTE_MINUTES = 24 * 60


@dataclass(frozen=True)
class Moved:
    """One message to repost: who said it and what to post."""

    author_id: int
    content: str


def repost_content(content: str, attachment_urls: Sequence[str] = ()) -> str | None:
    """Text for the repost: the message plus attachment links, capped at 2000 chars.
    None when there is nothing to post (e.g. a sticker-only message)."""
    text = "\n".join(part for part in (content.strip(), *attachment_urls) if part)
    if not text:
        return None
    return clip(text, MESSAGE_MAX)


def pick_messages(
    messages: Iterable[tuple[int, datetime, str, Sequence[str]]],
    user_ids: Iterable[int],
    since: datetime,
) -> list[Moved]:
    """(author_id, created_at, content, attachment_urls) -> the targets' messages
    at or after `since`, oldest first, that have something to repost."""
    wanted = set(user_ids)
    picked = sorted((m for m in messages if m[0] in wanted and m[1] >= since), key=lambda m: m[1])
    return [
        Moved(author, text)
        for author, _, content, urls in picked
        if (text := repost_content(content, urls)) is not None
    ]


def target_problem(*, is_self: bool, is_bot: bool, is_moderator: bool) -> str | None:
    """Why a member can't be bumped, or None."""
    if is_self:
        return "You can't bump yourself."
    if is_bot:
        return "Bots can't be bumped."
    if is_moderator:
        return "Moderators can't be bumped."
    return None


def skrum_notice(mentions: Sequence[str], source: str, moved: int) -> str:
    """Ping in #skrum telling the bumped members to continue there."""
    what = f"{moved} message{'s' if moved != 1 else ''} moved" if moved else "Nothing to move"
    return (
        f"🥊 {' '.join(mentions)}: take it here. "
        f"{what} from {source}; you're muted there for a while."
    )


def move_summary(moved: int, failed: int, held: int, muted: int, minutes: int) -> str:
    """The moderator's answer: `moved` messages (`failed` of them not
    reposted), `held` left behind (links still being checked), `muted` members."""
    text = f"Moved {moved - failed} messages; muted {muted} member(s) here for {minutes} min."
    if failed:
        text += f" {failed} couldn't be reposted."
    if held:
        text += f" {held} left here: their links are still being checked."
    return text


def source_notice(mentions: Sequence[str], skrum: str, minutes: int) -> str:
    """Note left in the original channel (sent without pings)."""
    return f"➡️ {' '.join(mentions)} moved to {skrum} (muted here for {minutes} min)."


def due(expiries: Iterable[tuple[int, int, str]], now: datetime) -> list[tuple[int, int]]:
    """(channel_id, user_id, expires_at ISO) rows that have expired."""
    return [(c, u) for c, u, at in expiries if datetime.fromisoformat(at) <= now]


MOVED_SUFFIX = " (moved)"


def webhook_name(display_name: str) -> str:
    """The member's name for a #skrum repost, marked "(moved)"."""
    return member_webhook_name(display_name, MOVED_SUFFIX)
