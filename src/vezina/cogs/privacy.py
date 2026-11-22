"""Track when members leave and purge their data later (see vezina.privacy)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import discord
from discord.ext import commands, tasks

from vezina import privacy
from vezina.services.loops import survive

log = logging.getLogger(__name__)


class Privacy(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.purge_loop.start()

    async def cog_unload(self) -> None:
        self.purge_loop.cancel()

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if not member.bot:
            await privacy.mark_left(self.bot.db, member.id)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if not member.bot:
            await privacy.mark_returned(self.bot.db, member.id)

    @tasks.loop(hours=24)
    @survive
    async def purge_loop(self) -> None:
        days = self.bot.config.privacy.retain_departed_days
        cutoff = datetime.now(UTC) - timedelta(days=days)
        if purged := await privacy.purge_departed(self.bot.db, cutoff):
            log.info("purged the data of %d member(s) who left over %d days ago", purged, days)

    @purge_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Privacy(bot))
