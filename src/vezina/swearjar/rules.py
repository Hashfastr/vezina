"""Swear jar decisions, pure: which messages and channels count, the
#swear-jar line, the word families of the per-word boards, the word
autocomplete, the board's lines and the /cutover swears report.

The feed line never holds the word, a quote or a message link (the link would
show the word): who, where, when and the member's overall total. "Where" is
a link to the channel when every member, minors included, can see it, else
its name in plain text ("#penguins-general"; a link would read 'No Access'),
but "a private channel" for a staff channel.

Plain terms are compared in normalized form (leetspeak and all, as the matcher
reads them): "pr1ck" and "prick" are one word, counted under the first in
sorted order. A `re:` entry is compared exactly as listed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import discord

from vezina import names
from vezina.moderation.messages import USER_MESSAGE_TYPES
from vezina.moderation.wordlists import REGEX_PREFIX, WordMatcher, normalize
from vezina.services.text import join_lines

# mods-only categories (the parked ones too) and exile: not where members chat
UNCOUNTED_CATEGORIES = frozenset({names.STAFF, names.EXILE_CATEGORY})
UNCOUNTED_CHANNELS = frozenset({names.EXILE, names.SWEAR_JAR})


@dataclass(frozen=True)
class MessageSwears:
    """One counted message's per-term counts (all > 0)."""

    message_id: int
    channel_id: int
    user_id: int
    at: datetime
    counts: Mapping[str, int]


def counted_channel(channel_name: str | None, category_name: str | None) -> bool:
    """Whether swearing in this channel (for a thread: its parent) counts:
    not in Staff, Archive, Legacy or Exile, not #exile or #swear-jar itself."""
    if channel_name in UNCOUNTED_CHANNELS or category_name in UNCOUNTED_CATEGORIES:
        return False
    return not names.is_parked_category(category_name)


def counted_in(channel: Any) -> bool:
    """`counted_channel` for a channel or thread (a thread's parent decides)."""
    channel = getattr(channel, "parent", None) or channel
    category = getattr(getattr(channel, "category", None), "name", None)
    return counted_channel(getattr(channel, "name", None), category)


def hidden_channel_name(channel: Any) -> str | None:
    """The name to show for `channel` when not everyone sees it: its own (for
    a thread: its parent's, whose name holds no member's words), or None for a
    staff channel (Staff, Archive, Legacy: mods only), which stays unnamed."""
    channel = getattr(channel, "parent", None) or channel
    category = getattr(getattr(channel, "category", None), "name", None)
    if category == names.STAFF or names.is_parked_category(category):
        return None
    return getattr(channel, "name", None)


def counted_message(message: Any) -> bool:
    """Whether `message` is one whose swearing counts, its channel aside: a
    server message its author wrote, not a bot's, a webhook's (the link
    fixer's reposts would count twice), an app's reply or a system message."""
    return (
        message.guild is not None
        and not message.webhook_id
        and not message.author.bot
        and getattr(message, "interaction_metadata", None) is None
        and getattr(message, "type", discord.MessageType.default) in USER_MESSAGE_TYPES
    )


def swears_in(message: Any, matcher: WordMatcher) -> MessageSwears | None:
    """What `message` adds to the swear jar: None when it doesn't count
    (`counted_message`, `counted_in`) or holds no swearing. Only what the
    member typed: a forward's text isn't theirs."""
    if not counted_message(message) or not counted_in(message.channel):
        return None
    counts = matcher.counts(message.content)
    if not counts:
        return None
    return MessageSwears(
        message.id, message.channel.id, message.author.id, message.created_at, counts
    )


def feed_line(user_id: int, channel: int | str | None, at: datetime, added: int, total: int) -> str:
    """'<@member> swore in <#channel> · <t:…:t> · total **142**', plus ' · +3'
    when the message held several; never the word. The member is a clickable
    mention that never pings: #swear-jar is sent with NO_PINGS. `channel` is
    an id (linked), a name (a channel not everyone sees: plain '#name', a
    link to it would read 'No Access') or None (a staff channel: 'in a
    private channel')."""
    if channel is None:
        where = "a private channel"
    elif isinstance(channel, str):
        where = f"#{channel}"
    else:
        where = f"<#{channel}>"
    line = f"<@{user_id}> swore in {where} · <t:{int(at.timestamp())}:t>"
    line += f" · total **{total}**"
    return f"{line} · +{added}" if added > 1 else line


def family(word: str, terms: Iterable[str]) -> frozenset[str]:
    """The terms a per-word board covers: `word` and the listed terms that
    start with it once normalized ("fuck": fucked, fucker, fucking...;
    "pr1ck": prick, prickhead, pricks). A `re:` entry covers only itself."""
    if word.startswith(REGEX_PREFIX):
        return frozenset({word})
    stem = normalize(word)
    covered = {t for t in terms if not t.startswith(REGEX_PREFIX) and normalize(t).startswith(stem)}
    return frozenset({word, *covered})


def offered(term: str, typed: str) -> bool:
    """Whether the word autocomplete offers `term` for what was typed: it
    starts with it once both are normalized ("pri" offers pr1ck); a `re:`
    entry when it starts with the typed text as is."""
    if term.startswith(REGEX_PREFIX):
        return term.startswith(typed)
    return normalize(term).startswith(normalize(typed))


def board_lines(board: Sequence[tuple[int, int]]) -> list[str]:
    """'1. <@member> · **142**' per (user_id, count), best first."""
    return [f"{rank}. <@{user}> · **{count}**" for rank, (user, count) in enumerate(board, 1)]


@dataclass
class BackfillTally:
    """What a /cutover swears run did: messages read, swearing messages it
    counted (not counted before), channels read, and the channels and threads
    it couldn't read (no access), by mention."""

    scanned: int = 0
    counted: int = 0
    channels: int = 0
    skipped: list[str] = field(default_factory=list)

    def report(self) -> str:
        """The moderator's answer: the totals, then the skipped channels."""
        lines = [
            f"Swear jar count done: {self.scanned:,} messages read in {self.channels:,} "
            f"channels and threads, {self.counted:,} swearing messages newly counted."
        ]
        if self.skipped:
            lines.append(f"Skipped (no access): {len(self.skipped):,}")
            lines.extend(self.skipped)
        return join_lines(lines)
