"""Private replies to slash commands, including ones that take longer than Discord waits."""

from __future__ import annotations

import contextlib
from typing import Any

import discord

from vezina.services.text import NO_PINGS


async def reply(interaction: discord.Interaction, text: str, **kwargs: Any) -> None:
    """Answer privately (ephemeral): the interaction's response, or a followup
    once it was already answered or deferred."""
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True, **kwargs)
    else:
        await interaction.response.send_message(text, ephemeral=True, **kwargs)


async def reply_late(interaction: discord.Interaction, text: str) -> None:
    """Follow up a deferred interaction with `text`. A long job (a feed backfill,
    /refresh) can outlive the 15-minute interaction token; then the reply goes
    to the channel instead (mentioning no one)."""
    try:
        await interaction.followup.send(text, ephemeral=True)
    except discord.HTTPException:
        channel = interaction.channel
        if not isinstance(channel, discord.abc.Messageable):
            raise
        await channel.send(text, allowed_mentions=NO_PINGS)


async def answer(
    interaction: discord.Interaction,
    public: bool,
    content: str | None = None,
    *,
    embed: discord.Embed | None = None,
    file: discord.File | None = None,
) -> None:
    """Follow up a command deferred with `defer(ephemeral=not public)`: posted
    in the channel for everyone (mentioning no one), or only for the caller."""
    kwargs: dict[str, Any] = {"ephemeral": not public}
    if content is not None:
        kwargs["content"] = content
    if embed is not None:
        kwargs["embed"] = embed
    if file is not None:
        kwargs["file"] = file
    if public:
        kwargs["allowed_mentions"] = NO_PINGS
    await interaction.followup.send(**kwargs)


async def refuse(interaction: discord.Interaction, public: bool, text: str) -> None:
    """A deferred command's error, only for the caller. A public command's
    first followup would fill its public "thinking…" message (its ephemeral
    flag ignored): that message is deleted first."""
    if public:
        with contextlib.suppress(discord.HTTPException):
            await interaction.delete_original_response()
    await interaction.followup.send(text, ephemeral=True)
