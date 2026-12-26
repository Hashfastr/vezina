"""Archive cog: periodic pruning of the Archive category."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from discord.ext import commands, tasks

from vezina.services.archive import prune_archive
from vezina.services.guild import main_guild
from vezina.services.loops import survive

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)


class Archive(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.prune.start()

    async def cog_unload(self) -> None:
        self.prune.cancel()

    @tasks.loop(hours=6)
    @survive
    async def prune(self) -> None:
        # archive rows aren't per guild: pruning from any other guild would drop
        # rows of channels it can't see
        guild = main_guild(self.bot)
        if guild is None:
            return
        pruned = await prune_archive(
            guild, self.bot.db, retain_days=self.bot.config.archive.retain_days
        )
        if pruned:
            log.info("pruned %d archived channels in %s", len(pruned), guild.name)

    @prune.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Archive(bot))
