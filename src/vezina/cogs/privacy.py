"""Track when members leave and purge their data later (see vezina.privacy)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import discord
from discord.ext import commands, tasks

from vezina import privacy
from vezina.services.guild import main_guild
from vezina.services.loops import survive

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)


class Privacy(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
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

    async def sync_members(self) -> None:
        """Mark leaves and rejoins that happened while the bot was offline. Skipped
        until the member list is complete, or present members would be marked left."""
        guild = main_guild(self.bot)
        if guild is None or not guild.chunked:
            return
        left, returned = await privacy.sync_departures(self.bot.db, (m.id for m in guild.members))
        if left or returned:
            log.info("caught up on %d departure(s) and %d return(s)", left, returned)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self.sync_members()  # on_ready also follows reconnects

    @tasks.loop(hours=24)
    @survive
    async def purge_loop(self) -> None:
        # first: a member who rejoined while offline must not be purged on a stale left_at
        await self.sync_members()
        days = self.bot.config.privacy.retain_departed_days
        cutoff = datetime.now(UTC) - timedelta(days=days)
        if purged := await privacy.purge_departed(self.bot.db, cutoff):
            log.info("purged the data of %d member(s) who left over %d days ago", purged, days)

    @purge_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Privacy(bot))
