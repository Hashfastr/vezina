"""/refresh: force the periodic updates to run now (standings, stock
tickers, the game schedule, feeds) instead of waiting for their loops. Server moderators only
(manage server); each part reports how it went in one ephemeral reply."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal, cast

import discord
from discord import app_commands
from discord.ext import commands

from vezina import names
from vezina.cogs.standings import refresh_standings
from vezina.nhl.models import StandingRow
from vezina.permissions import MODERATOR, moderator_only
from vezina.services.cogs import loaded_cog
from vezina.services.replies import reply_late

if TYPE_CHECKING:
    from vezina.bot import Vezina
    from vezina.cogs.feeds import Feeds
    from vezina.cogs.games import Games
    from vezina.cogs.stocks import Stocks

log = logging.getLogger(__name__)
Target = Literal["all", "standings", "tickers", "games", "feeds"]


async def refresh_parts(
    bot: Any, guild: discord.Guild, what: Target, backfill_days: int | None = None
) -> list[str]:
    """Run the chosen refreshes in order; one status line each. A failing part
    is reported and the others still run. Standings and tickers share one fetch
    of the standings. With `backfill_days`, feeds are backfilled that many days
    instead of polled."""
    fetched: list[StandingRow] | Exception | None = None

    async def rows() -> list[StandingRow]:  # fetched on first use, failure included
        nonlocal fetched
        if fetched is None:
            try:
                result: list[StandingRow] = await bot.nhl.standings()
            except Exception as exc:
                fetched = exc
                raise
            fetched = result
        if isinstance(fetched, Exception):
            raise fetched
        return fetched

    # with the tickers also forced, the standings don't trigger a background reprice
    notify = what != "all"
    parts: dict[str, Callable[[], Awaitable[str]]] = {
        "standings": lambda: _standings(bot, guild, rows, notify),
        "tickers": lambda: _tickers(bot, rows),
        "games": lambda: _games(bot),
        "feeds": lambda: _feeds(bot, backfill_days),
    }
    lines = []
    for name, run in parts.items():
        if what not in ("all", name):
            continue
        try:
            lines.append(await run())
        except Exception as exc:
            log.exception("/refresh %s failed", name)
            lines.append(f"❌ {name.capitalize()}: {type(exc).__name__}: {exc}"[:300])
    return lines


Rows = Callable[[], Awaitable[list[StandingRow]]]


async def _standings(bot: Any, guild: discord.Guild, rows: Rows, notify: bool = True) -> str:
    if await refresh_standings(bot, guild, force=True, rows=await rows(), notify=notify):
        return "✅ Standings redrawn."
    return f"⚠️ Standings: no #{names.STANDINGS} channel."


async def _tickers(bot: Any, rows: Rows) -> str:
    stocks: Stocks | None = loaded_cog(bot, "Stocks")
    if stocks is None:
        return "⚠️ Tickers: not loaded."
    result = await stocks.reprice(await rows(), force=True)
    return f"✅ Tickers: {result.summary()}."


async def _games(bot: Any) -> str:
    games: Games | None = loaded_cog(bot, "Games")
    if games is None:
        return "⚠️ Games: not loaded."
    await games.schedule_tick()
    return "✅ Game schedule checked (channels opened/closed as due)."


async def _feeds(bot: Any, backfill_days: int | None = None) -> str:
    feeds: Feeds | None = loaded_cog(bot, "Feeds")
    if feeds is None:
        return "⚠️ Feeds: not loaded."
    if backfill_days:
        return f"✅ Feeds: {await feeds.backfill_text(backfill_days, None)}"
    polled, failed = await feeds.poll_all()
    note = f", {failed} failed (see logs)" if failed else ""
    return f"✅ Feeds: {polled} polled{note}."


class Refresh(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    @app_commands.command(
        name="refresh", description="Refresh standings, tickers, games and feeds now"
    )
    @app_commands.describe(
        what="What to refresh (default: everything)",
        backfill_days="Feeds: post what they miss from this many days back (1-7)",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(MODERATOR)
    @moderator_only()
    async def refresh(
        self,
        interaction: discord.Interaction,
        what: Target = "all",
        backfill_days: app_commands.Range[int, 1, 7] | None = None,
    ) -> None:
        if interaction.guild is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        lines = await refresh_parts(self.bot, interaction.guild, cast(Target, what), backfill_days)
        await reply_late(interaction, "\n".join(lines))  # a backfill can take a while


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Refresh(bot))
