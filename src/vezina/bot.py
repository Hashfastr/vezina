"""Bot construction: intents, shared services, and cog loading."""

from __future__ import annotations

import logging
import pkgutil

import discord
from discord.ext import commands

from vezina import cogs
from vezina.config import Config
from vezina.db import Database
from vezina.nhl.client import NHLClient

log = logging.getLogger(__name__)


def cog_modules() -> list[str]:
    """Every module in vezina.cogs is an extension exposing `async setup(bot)`."""
    return sorted(f"{cogs.__name__}.{m.name}" for m in pkgutil.iter_modules(cogs.__path__))


def make_intents() -> discord.Intents:
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    intents.reactions = True
    return intents


class Vezina(commands.Bot):
    """The bot. Holds config and shared services (db, nhl) for cogs."""

    db: Database
    nhl: NHLClient

    def __init__(self, config: Config) -> None:
        super().__init__(command_prefix=commands.when_mentioned, intents=make_intents())
        self.config = config

    async def setup_hook(self) -> None:
        self.db = await Database.open(self.config.bot.db_path)
        self.nhl = NHLClient()
        for name in cog_modules():
            await self.load_extension(name)
            log.info("loaded cog %s", name)
        if self.config.bot.guild_id:
            guild = discord.Object(id=self.config.bot.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)

    async def close(self) -> None:
        await super().close()
        if hasattr(self, "nhl"):
            await self.nhl.close()
        if hasattr(self, "db"):
            await self.db.close()
