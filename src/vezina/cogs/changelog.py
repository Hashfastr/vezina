"""/change-log: what changed in Vezina since the last tagged release (server
moderators). The notes are vezina/changelog.md, shipped inside the package
(the container has no git), parsed by vezina.changelog; replies are ephemeral
embeds, split to fit Discord's limits.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from vezina import changelog
from vezina.permissions import MODERATOR, moderator_only
from vezina.services.text import clip

if TYPE_CHECKING:
    from vezina.bot import Vezina

COLOUR = 0x0B1F3A
CHOICE_NAME_MAX = 100  # Discord's limit on an autocomplete choice's name
SHOWN_VERSION_MAX = 40  # of an unknown version echoed back (a reply holds 2000)
MAX_CHOICES = 25


def embed(page: changelog.Page) -> discord.Embed:
    return discord.Embed(title=page.title, description=page.description, colour=COLOUR)


class ChangeLog(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.changelog = changelog.load()

    def pages(self, version: str | None, announcement: bool) -> list[changelog.Page] | str:
        """The embeds to show, or a note when there are none."""
        notes = self.changelog
        if version:
            section = notes.find(version)
            if section is None:
                known = ", ".join(notes.versions()) or "none"
                shown = clip(version, SHOWN_VERSION_MAX)
                return f"No version {shown!r} in the change log (versions: {known})."
            sections: tuple[changelog.Section, ...] = (section,)
        else:
            sections = notes.since_baseline()
            if not sections:
                return f"No changes since {notes.baseline}."
        if announcement:
            sections = tuple(s for s in sections if s.announcement)
            if not sections:
                return "No announcement written for that."
        return [
            page for s in sections for page in changelog.section_pages(s, announcement=announcement)
        ]

    @app_commands.command(
        name="change-log", description="What changed in Vezina since the last release"
    )
    @app_commands.describe(
        version="Show one version only (default: everything since the last release)",
        announcement="True for the short version for members, ready for #announcements",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(MODERATOR)
    @moderator_only()
    async def change_log(
        self,
        interaction: discord.Interaction,
        version: str | None = None,
        announcement: bool = False,
    ) -> None:
        pages = self.pages(version, announcement)
        if isinstance(pages, str):
            await interaction.response.send_message(pages, ephemeral=True)
            return
        first, *rest = changelog.batches(pages)
        await interaction.response.send_message(embeds=[embed(p) for p in first], ephemeral=True)
        for batch in rest:
            await interaction.followup.send(embeds=[embed(p) for p in batch], ephemeral=True)

    @change_log.autocomplete("version")
    async def version_autocomplete(
        self, _interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        typed = current.strip().lower()
        return [
            app_commands.Choice(name=s.heading[:CHOICE_NAME_MAX], value=s.version)
            for s in self.changelog.sections
            if typed in s.heading.lower()
        ][:MAX_CHOICES]


async def setup(bot: Vezina) -> None:
    await bot.add_cog(ChangeLog(bot))
