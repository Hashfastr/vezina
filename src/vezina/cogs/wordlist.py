"""/wordlist: moderators add or remove words without a restart, and check text.

Changes go to custom.txt in the datasets dir (vezina.moderation.custom), then
the Moderation cog reloads its detectors. Replies are ephemeral and words are
spoilered; #mod-log says what changed but never the word (it is in the
journal only). Adding a `re:` entry switched off for running out of time
switches it back on; /wordlist check names the switched-off ones.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from vezina.cogs.moderation import COG_NAME as MODERATION_COG
from vezina.moderation import custom
from vezina.moderation.wordlists import Wordlists, datasets_dir, reenable_regex
from vezina.modlog import record
from vezina.permissions import MODERATOR, moderator_only
from vezina.services.cogs import loaded_cog
from vezina.services.text import clip

if TYPE_CHECKING:
    from vezina.bot import Vezina
    from vezina.cogs.moderation import Moderation

CHECK_MAX = 1000


class Wordlist(commands.Cog):
    group = app_commands.Group(
        name="wordlist",
        description="Words auto-moderation removes",
        guild_only=True,
        default_permissions=MODERATOR,
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    @property
    def data_dir(self) -> Path:
        return datasets_dir(self.bot.config.moderation.datasets_dir)

    def reload(self) -> None:
        """Make the Moderation cog use the changed lists now."""
        moderation: Moderation | None = loaded_cog(self.bot, MODERATION_COG)
        if moderation is not None:
            moderation.reload_wordlists()

    async def _edit(self, interaction: discord.Interaction, word: str, action: str) -> None:
        try:
            term = custom.clean_term(word)
        except custom.TermError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        path = custom.custom_path(self.data_dir)
        words = Wordlists.load(self.data_dir)
        edit = custom.add if action == "add" else custom.remove
        change = edit(custom.read_lines(path), term, words)
        if change.changed:
            custom.write_lines(path, change.lines)
            if action == "add":
                reenable_regex(term)
            self.reload()
            what = "added a word to" if action == "add" else "removed a word from"
            record(
                self.bot,
                "wordlist",
                f"📝 {interaction.user.mention} {what} the word lists (/wordlist)",
                action=action,
                word=term,
                by=interaction.user.id,
                result=change.message,
            )
        await interaction.response.send_message(change.message, ephemeral=True)

    @group.command(name="add", description="Remove messages containing a word (with a warning)")
    @app_commands.describe(word="Word or phrase; `re:` for a regex")
    @moderator_only()
    async def add(self, interaction: discord.Interaction, word: str) -> None:
        await self._edit(interaction, word, "add")

    @group.command(name="remove", description="Stop removing a word (custom or shipped list)")
    @app_commands.describe(word="The listed word, exactly")
    @moderator_only()
    async def remove(self, interaction: discord.Interaction, word: str) -> None:
        await self._edit(interaction, word, "remove")

    @group.command(name="check", description="Which word lists some text matches")
    @app_commands.describe(text="Text to test")
    @moderator_only()
    async def check(self, interaction: discord.Interaction, text: str) -> None:
        words = Wordlists.load(self.data_dir)
        found = custom.check(words, clip(text, CHECK_MAX))
        limit = self.bot.config.moderation.excess_cussing
        lines = [
            f"{custom.EFFECTS[name]} ({term}, removed at {limit})"
            if name == "profanity"
            else f"{custom.EFFECTS[name]} (||{term}||)"
            for name, term in found
        ] or ["No list matches."]
        lines += [
            f"{name}.txt: ||{term}|| is switched off (it ran too long on messages); "
            "`/wordlist add` it to switch it back on."
            for name, term in custom.switched_off(words)
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Wordlist(bot))
