"""Messages the bot keeps up to date: references stored in kv as
"channel_id:message_id", fetching them, and whether their embed is current."""

from __future__ import annotations

from typing import Any

import discord


def format_ref(channel_id: int, message_id: int) -> str:
    return f"{channel_id}:{message_id}"


def parse_ref(value: str | None) -> tuple[int, int] | None:
    """Parse a kv 'channel_id:message_id' value; None if absent or malformed."""
    try:
        channel_id, message_id = (int(x) for x in (value or "").split(":"))
    except ValueError:
        return None
    return channel_id, message_id


def message_in(value: str | None, channel_id: int) -> int | None:
    """The referenced message's id if it is in `channel_id`; None if it is
    elsewhere, absent or malformed."""
    ref = parse_ref(value)
    return ref[1] if ref is not None and ref[0] == channel_id else None


async def fetch_ref(channel: Any, ref: tuple[int, int] | None) -> Any | None:
    """The referenced message if it still exists in `channel`, else None."""
    if ref is None or ref[0] != channel.id:
        return None
    try:
        return await channel.fetch_message(ref[1])
    except discord.NotFound:
        return None


def same_embed(message: Any, embed: discord.Embed) -> bool:
    """Whether `message` already shows `embed` (its title and description)."""
    if not message.embeds:
        return False
    shown = message.embeds[0]
    return (shown.title, shown.description) == (embed.title, embed.description)
