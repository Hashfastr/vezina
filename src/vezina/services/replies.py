"""Private replies to slash commands, including ones that take longer than Discord waits."""

from __future__ import annotations

from typing import Any

import discord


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
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
