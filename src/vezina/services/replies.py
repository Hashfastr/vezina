"""Replies to slash commands that may take longer than Discord waits."""

from __future__ import annotations

import discord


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
