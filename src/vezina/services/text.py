"""Fit text into Discord's limits (messages 2000, audit-log reasons 512, embeds)."""

from __future__ import annotations

import discord

NO_PINGS = discord.AllowedMentions.none()  # post text that mentions no one
MESSAGE_MAX = 2000
REASON_MAX = 500  # audit-log reasons are capped at 512; leave room
EMBED_DESCRIPTION_MAX = 4096
EMBED_FIELD_MAX = 1024  # an embed field's value
NHL_DOWN = "Couldn't reach the NHL right now; try again in a minute."  # the NHL API failed


def clip(text: str, limit: int) -> str:
    """`text`, cut to `limit` characters with an ellipsis when it was longer."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def join_lines(lines: list[str], limit: int = MESSAGE_MAX) -> str:
    """Join lines, replacing the overflow with an '…and N more' line to fit `limit`."""
    out: list[str] = []
    size = 0
    for i, line in enumerate(lines):
        if size + len(line) + 1 > limit - 20:
            out.append(f"…and {len(lines) - i} more")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)
