"""Bot construction: intents, shared services, and cog loading."""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from vezina.config import Config

log = logging.getLogger(__name__)

# Cogs are added here as they are implemented; each is a module exposing `setup(bot)`.
COGS: list[str] = []


def make_intents() -> discord.Intents:
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    intents.reactions = True
    return intents


class Vezina(commands.Bot):
    """The bot. Holds config and shared services (db, nhl client) for cogs."""

    def __init__(self, config: Config) -> None:
        super().__init__(command_prefix=commands.when_mentioned, intents=make_intents())
        self.config = config

    async def setup_hook(self) -> None:
        for name in COGS:
            await self.load_extension(name)
            log.info("loaded cog %s", name)
        if self.config.bot.guild_id:
            guild = discord.Object(id=self.config.bot.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
