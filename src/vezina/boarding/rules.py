"""When a post is boarded and what the #boarding posts say. Pure.

A post's score is its number of unique reactors: everyone who reacted, once,
however many emojis they added; bots, the post's author and `established`-
failing (new: likely alt) accounts don't count. Posts by bots aren't scored.
It is boarded when the score is more than one standard deviation above the
server's average score, taken over every post of the last STATS_WINDOW_DAYS
anyone reacted to that hasn't been boarded (the post itself left out). Until
`min_history` such posts exist nothing is boarded, and never below
`min_reactors`.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from vezina.services.text import MESSAGE_MAX, clip

STATS_WINDOW_DAYS = 30  # the average is taken over posts this recent


def established(
    created_at: datetime,
    joined_at: datetime | None,
    now: datetime,
    *,
    min_account_days: int,
    min_member_days: int,
) -> bool:
    """Whether a reactor counts: a Discord account and a server membership old
    enough that a fresh alt can't pile onto a post (unknown join date: no)."""
    if joined_at is None:
        return False
    return created_at <= now - timedelta(days=min_account_days) and joined_at <= now - timedelta(
        days=min_member_days
    )


@dataclass(frozen=True)
class Stats:
    """Unique-reactor counts of the comparison posts."""

    count: int
    mean: float
    std: float

    @classmethod
    def from_sums(cls, count: int, total: float, squares: float) -> Stats:
        """From n, sum(x) and sum(x²) (population standard deviation)."""
        if count <= 0:
            return cls(0, 0.0, 0.0)
        mean = total / count
        return cls(count, mean, math.sqrt(max(0.0, squares / count - mean * mean)))

    @property
    def bar(self) -> float:
        """The score a post must exceed: mean + one standard deviation."""
        return self.mean + self.std


def qualifies(reactors: int, stats: Stats, *, min_reactors: int, min_history: int) -> bool:
    """Whether a post with `reactors` unique reactors is boarded."""
    if stats.count < max(1, min_history):
        return False
    return reactors >= min_reactors and reactors > stats.bar


def header(
    *,
    reactors: int,
    emojis: Sequence[str],
    author: str,
    channel: str,
    created_at: datetime,
    jump_url: str,
) -> str:
    """Vezina's line before the copy: how many reacted, with what, who posted,
    where and when (Discord shows the time in each reader's time zone)."""
    shown = " ".join(emojis[:10])
    when = f"<t:{int(created_at.timestamp())}:f>"
    people = f"{reactors} {'person' if reactors == 1 else 'people'}"
    first = f"🛫 **{people}** reacted" + (f" {shown}" if shown else "")
    return clip(f"{first}\n{author} in {channel} · {when} · [Jump]({jump_url})", MESSAGE_MAX)


def copy_content(content: str, extras: Sequence[str] = ()) -> str:
    """The copy's text: the post, then links/notes for what couldn't be re-sent
    (oversized attachments, stickers). Never empty: Discord rejects that."""
    text = "\n".join(part for part in (content.strip(), *extras) if part)
    return clip(text, MESSAGE_MAX) if text else "*(no text)*"


def fit_attachments(sizes: Sequence[int], limit: int) -> list[bool]:
    """Which attachments (in order) can be re-uploaded within `limit` bytes in
    total; the rest are linked instead. At most 10 (Discord's cap)."""
    used, out = 0, []
    for i, size in enumerate(sizes):
        ok = i < 10 and used + size <= limit
        used += size if ok else 0
        out.append(ok)
    return out
