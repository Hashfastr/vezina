"""Where an exiled member can still see past the Exiled role (vezina-3nb).

cogs.exile leaves an exiled member the Exiled role and the managed roles
Discord won't let the bot take off (Server Booster, Twitch or YouTube
subscriber roles). In a channel, Discord applies every role's allow after
every role's deny, so such a role's View Channel allow beats the Exiled
deny there, and a managed role granting Administrator sees everything. A bot's
own managed role is never held by a member, so it doesn't count. Reported to
the moderators (cogs.exile); only an edit of that role's overwrites, or a ban,
closes the gap.

A member's own overwrite is applied after every role's, so its View Channel
allow beats the Exiled deny too (`own_allows`): cogs.exile takes those allows
out, and reports the ones it couldn't.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from vezina import names


@dataclass(frozen=True)
class Escape:
    role: str  # the managed role's name
    channels: tuple[str, ...] = ()  # the channels its View Channel allows show
    administrator: bool = False  # it grants Administrator: every channel


def _allowed(target: Any, channels: Iterable[Any]) -> list[Any]:
    """The channels (#exile and its category aside) whose overwrite for
    `target` allows View Channel."""
    return [
        c
        for c in channels
        if c.name not in (names.EXILE, names.EXILE_CATEGORY)
        and c.overwrites_for(target).view_channel is True
    ]


def escape(role: Any, channels: Iterable[Any]) -> Escape | None:
    """What a member-held managed `role` shows an exiled member past the
    Exiled deny (#exile and its category aside), or None."""
    if not role.managed or role.is_bot_managed():
        return None
    if role.permissions.administrator:
        return Escape(role.name, administrator=True)
    shown = tuple(c.name for c in _allowed(role, channels))
    return Escape(role.name, shown) if shown else None


def own_allows(member: Any, channels: Iterable[Any]) -> list[Any]:
    """The channels (#exile and its category aside) where `member`'s own
    overwrite allows View Channel."""
    return _allowed(member, channels)


def member_escapes(member: Any, channels: Iterable[Any]) -> list[Escape]:
    """The escapes of the managed roles `member` holds."""
    channels = list(channels)
    return [e for r in member.roles if (e := escape(r, channels)) is not None]


def describe(escapes: Iterable[Escape], limit: int = 5) -> str:
    """'@Server Booster (#lounge, #perks)', joined by '; '."""
    parts = []
    for e in escapes:
        if e.administrator:
            parts.append(f"@{e.role} (Administrator: every channel)")
            continue
        parts.append(f"@{e.role} ({channel_list(e.channels, limit)})")
    return "; ".join(parts)


def channel_list(channels: Iterable[str], limit: int = 5) -> str:
    """'#lounge, #perks, +3 more' from channel names."""
    channels = list(channels)
    shown = [f"#{c}" for c in channels[:limit]]
    more = f", +{len(channels) - limit} more" if len(channels) > limit else ""
    return ", ".join(shown) + more
