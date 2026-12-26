"""/feedback: anonymous feedback to the moderators, posted in #feedback.

Anyone may use it (exiled members too). Who sent it is never stored, logged
or shown: the activity log skips the command (cogs.activity PRIVATE_COMMANDS),
the mod log isn't told, and the per-member cooldown lives in memory only.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from vezina import names
from vezina.services.cooldowns import Cooldown
from vezina.services.defang import defang_links
from vezina.services.guild import live_text_channel, main_guild
from vezina.services.text import MESSAGE_MAX, NO_PINGS, clip

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
COOLDOWN = timedelta(minutes=5)
TEXT_MAX = 1500
HEADER = "📝 **Anonymous feedback**"
SENT = "Sent anonymously to the moderators. Thanks!"
FAILED = "Sorry, that couldn't be delivered. Please try again later."


def feedback_post(text: str) -> str:
    """The #feedback message: a header, then the text quoted line by line, with
    its links defanged (posted under the bot's name, so none may be clickable)."""
    lines = defang_links(text.strip(), code=False).splitlines()
    quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in lines)
    return clip(f"{HEADER}\n{quoted}", MESSAGE_MAX)


class FeedbackModal(discord.ui.Modal, title="Anonymous feedback"):
    text: discord.ui.TextInput = discord.ui.TextInput(
        label="What should the moderators know?",
        style=discord.TextStyle.paragraph,
        max_length=TEXT_MAX,
        placeholder="Your name is not attached to this.",
    )

    def __init__(self, cog: Feedback) -> None:
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.deliver(interaction, str(self.text.value))


class Feedback(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.cooldown = Cooldown(COOLDOWN)

    @app_commands.command(name="feedback", description="Send anonymous feedback to the moderators")
    @app_commands.guild_only()
    async def feedback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(FeedbackModal(self))

    async def deliver(self, interaction: discord.Interaction, text: str) -> None:
        if not text.strip():
            await interaction.response.send_message("Nothing to send.", ephemeral=True)
            return
        if wait := self.cooldown.wait(interaction.user.id, datetime.now(UTC)):
            minutes = max(1, round(wait.total_seconds() / 60))
            await interaction.response.send_message(
                f"You just sent feedback. Try again in {minutes} min.", ephemeral=True
            )
            return
        guild = interaction.guild or main_guild(self.bot)
        channel = live_text_channel(guild, names.FEEDBACK) if guild else None
        try:
            if channel is None:
                raise LookupError(f"#{names.FEEDBACK} missing")
            await channel.send(feedback_post(text), allowed_mentions=NO_PINGS, suppress_embeds=True)
        except (discord.HTTPException, LookupError) as exc:
            log.warning("feedback not delivered: %s", type(exc).__name__)  # never who
            self.cooldown.forget(interaction.user.id)
            await interaction.response.send_message(FAILED, ephemeral=True)
            return
        await interaction.response.send_message(SENT, ephemeral=True)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Feedback(bot))
