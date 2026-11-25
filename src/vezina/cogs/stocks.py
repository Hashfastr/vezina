"""Stocks game cog: /stocks commands and the #tickers board.

Prices follow the standings (stocks.market.prices): every standings refresh
(cogs.standings dispatches `standings_updated`) reprices the teams, records
the ones that changed and tops up accounts that fell under the floor.
Each team has one message in #tickers, stored in kv `stocks:ticker:<TEAM>` as
"channel_id:message_id" and edited in place. A ticker is redrawn only when its
price history changed since it was drawn (services.render_state, kv
`stocks:ticker_drawn:<TEAM>`) or the drawing is older than REDRAW_AFTER, so
its chart still runs close to now. /setup checks the messages still exist
(one history read) and reposts missing ones; /refresh redraws them all.

Trading needs a finished onboarding and is closed on a team while its puck is
in play (stocks.market.closed_reason).
"""

from __future__ import annotations

import asyncio
import io
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from vezina import names
from vezina.cogs.schedule import channel_team
from vezina.cogs.team_actions import main_guild
from vezina.games import store as games
from vezina.games.render import LOGO_DIR
from vezina.nhl.models import StandingRow
from vezina.nhl.teams import BY_ABBREV, TEAMS, Team
from vezina.onboarding.store import get_profile
from vezina.services import render_state
from vezina.stocks import chart, market
from vezina.stocks import store as stocks
from vezina.stocks.store import TradeError

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
PRICES_AT = "stocks:prices_at"  # when prices last followed the standings
BACKFILLED = "stocks:backfilled"  # set once the past prices were loaded
BACKFILL_DAYS = 14
REDRAW_AFTER = timedelta(hours=6)  # redraw unchanged tickers this often anyway
COLOUR = 0x4B5260


def ticker_key(team: str) -> str:
    return f"stocks:ticker:{team}"


def drawn_key(team: str) -> str:
    """kv key of the render_state of a team's ticker."""
    return f"stocks:ticker_drawn:{team}"


async def existing_messages(channel: Any, ids: list[int]) -> set[int]:
    """Which of `ids` still exist in `channel`: one history read from the
    oldest of them (a page per 100 messages) instead of a fetch per message."""
    if not ids:
        return set()
    after = discord.Object(id=min(ids) - 1)
    wanted = set(ids)
    return {m.id async for m in channel.history(limit=None, after=after) if m.id in wanted}


def rgb(team: Team) -> tuple[int, int, int]:
    return (team.color >> 16) & 0xFF, (team.color >> 8) & 0xFF, team.color & 0xFF


def find_team(text: str) -> Team | None:
    """A team by abbreviation or (part of) its name: 'chi', 'Blackhawks'."""
    text = text.strip()
    if (team := BY_ABBREV.get(text.upper())) is not None:
        return team
    matches = [t for t in TEAMS if text.lower() in t.name.lower()]
    return matches[0] if len(matches) == 1 else None


def holdings_lines(acct: stocks.Account, price: dict[str, int]) -> list[str]:
    return [
        f"`{team}` {shares} x {price.get(team, 1)} = **{shares * price.get(team, 1)}**"
        for team, shares in sorted(acct.holdings.items())
    ]


@dataclass(frozen=True)
class Repriced:
    changed: list[str]  # teams whose price moved
    backfilled: int  # past price points loaded (first run only)
    drawn: int  # ticker messages posted or redrawn

    def summary(self) -> str:
        parts = [f"{self.drawn} tickers redrawn"]
        if self.backfilled:
            parts.append(f"{self.backfilled} past prices loaded")
        if self.changed:
            parts.append(f"{len(self.changed)} prices moved")
        return ", ".join(parts)


async def tickers_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step: price the teams (loading the past prices the first time)
    and post or redraw every ticker."""
    cog = bot.get_cog("Stocks")
    if cog is None:
        return None
    try:
        rows = await bot.nhl.standings()
    except httpx.HTTPError as exc:
        return f"Stock tickers skipped: {exc}"
    return f"Stock tickers: {(await cog.reprice(rows, verify=True)).summary()}."


class Stocks(commands.Cog):
    setup_steps = ((40, tickers_step),)  # run by /setup, see cogs.setup.collect_steps
    group = app_commands.Group(
        name="stocks", description="Trade fake points on team stocks", guild_only=True
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.lock = asyncio.Lock()  # one repricing / ticker update at a time

    # ---- prices and tickers ---------------------------------------------

    @commands.Cog.listener()
    async def on_standings_updated(self, rows: list[StandingRow]) -> None:
        try:
            await self.reprice(rows)
        except Exception:
            log.exception("stocks repricing failed")

    async def reprice(
        self,
        rows: list[StandingRow],
        now: datetime | None = None,
        force: bool = False,
        verify: bool = False,
    ) -> Repriced:
        """Follow the standings: load the past prices if that never happened
        (backfill_once), record changed prices, apply the floor, and update the
        tickers (see update_tickers for `force` and `verify`)."""
        price = market.prices(rows)
        if not price:
            return Repriced([], 0, 0)
        try:
            backfilled = await self.backfill_once()
        except httpx.HTTPError as exc:  # retried on the next refresh
            log.warning("stocks backfill failed: %s", exc)
            backfilled = 0
        now = now or datetime.now(UTC)
        async with self.lock:
            db = self.bot.db
            changed = await stocks.record_prices(db, price, now)
            await db.kv_set(PRICES_AT, now.isoformat())
            await stocks.apply_floor_all(db, price)
            guild = main_guild(self.bot)
            drawn = 0
            if guild is not None:
                drawn = await self.update_tickers(guild, now, force=force, verify=verify)
        return Repriced(changed, backfilled, drawn)

    async def backfill_once(self, today: date | None = None) -> int:
        """Load the last BACKFILL_DAYS of daily standings into the price history,
        once (kv BACKFILLED). Each day's prices are stamped at noon UTC. Returns
        how many price points were added (0 when already done). httpx errors
        propagate and leave it to be retried."""
        if await self.bot.db.kv_get(BACKFILLED):
            return 0
        today = today or datetime.now(UTC).date()
        days = []
        for back in range(BACKFILL_DAYS, 0, -1):
            day = today - timedelta(days=back)
            price = market.prices(await self.bot.nhl.standings(day))
            if price:
                days.append((datetime.combine(day, time(12), tzinfo=UTC), price))
        async with self.lock:
            added = await stocks.backfill(self.bot.db, days)
            await self.bot.db.kv_set(BACKFILLED, today.isoformat())
        return added

    async def current_prices(self) -> dict[str, int]:
        """Latest recorded prices; fetches the standings if none are stored yet."""
        price = await stocks.latest_prices(self.bot.db)
        if not price:
            await self.reprice(await self.bot.nhl.standings())
            price = await stocks.latest_prices(self.bot.db)
        return price

    async def update_tickers(
        self,
        guild: discord.Guild,
        now: datetime | None = None,
        force: bool = False,
        verify: bool = False,
    ) -> int:
        """Post missing tickers and redraw the ones whose price history changed
        since they were drawn or that were drawn REDRAW_AFTER ago or more
        (every one with `force`). With `verify`, stored messages are checked to
        still exist and reposted if not. Returns how many were posted or edited."""
        channel = discord.utils.get(guild.text_channels, name=names.TICKERS)
        if channel is None:
            return 0
        db = self.bot.db
        now = now or datetime.now(UTC)
        stored = {
            t.abbrev: _message_in(await db.kv_get(ticker_key(t.abbrev)), channel.id) for t in TEAMS
        }
        if verify:
            present = await existing_messages(channel, [m for m in stored.values() if m])
            stored = {team: m if m in present else None for team, m in stored.items()}
        done = 0
        for team in TEAMS:
            message_id = stored[team.abbrev]
            history = await stocks.history(db, team.abbrev)
            if not history:
                continue
            fp = render_state.fingerprint(history)
            if (
                message_id is not None
                and not force
                and await render_state.is_current(db, drawn_key(team.abbrev), fp, now, REDRAW_AFTER)
            ):
                continue
            png = await asyncio.to_thread(
                chart.render,
                team.abbrev,
                team.name,
                rgb(team),
                history,
                LOGO_DIR / f"{team.abbrev}.png",
                now,
            )
            await self._show_ticker(channel, team, png, message_id)
            await render_state.mark_drawn(db, drawn_key(team.abbrev), fp, now)
            done += 1
        return done

    async def _show_ticker(
        self, channel: Any, team: Team, png: bytes, message_id: int | None
    ) -> None:
        """Swap the chart into the team's ticker message, or post a new one."""
        embed, file = _ticker(team, png)
        if message_id is not None:
            try:
                await channel.get_partial_message(message_id).edit(embed=embed, attachments=[file])
                return
            except discord.NotFound:
                embed, file = _ticker(team, png)  # the file was consumed
        message = await channel.send(embed=embed, file=file)
        await self.bot.db.kv_set(ticker_key(team.abbrev), f"{channel.id}:{message.id}")

    # ---- trading checks ---------------------------------------------------

    async def closed(self, team: str, now: datetime) -> str | None:
        """Why `team` can't trade now (stocks.market.closed_reason), or None."""
        stamp = await self.bot.db.kv_get(PRICES_AT)
        prices_at = datetime.fromisoformat(stamp) if stamp else None
        for row in await games.list_active(self.bot.db):
            if team not in (row.away, row.home) or row.start_utc > now:
                continue
            pbp = None
            if row.final_at is None:
                try:
                    pbp = await self.bot.nhl.play_by_play(row.game_id)
                except httpx.HTTPError:
                    return "the game feed is unavailable; try again in a moment"
            game = market.GameNow(started=True, final_at=row.final_at, pbp=pbp)
            if reason := market.closed_reason(game, prices_at):
                return reason
        return None

    async def member_error(self, interaction: discord.Interaction) -> str | None:
        profile = await get_profile(self.bot.db, interaction.user.id)
        if profile is None or profile.onboarded_at is None:
            return "Finish onboarding in #welcome before trading."
        return None

    # ---- commands -----------------------------------------------------------

    @group.command(name="buy", description="Buy shares of a team")
    @app_commands.describe(team="Team abbreviation or name", shares="How many shares")
    async def buy(
        self,
        interaction: discord.Interaction,
        team: str,
        shares: app_commands.Range[int, 1, 100_000],
    ) -> None:
        await self.trade(interaction, team, shares, selling=False)

    @group.command(name="sell", description="Sell shares of a team (all if no amount)")
    @app_commands.describe(team="Team abbreviation or name", shares="How many (default: all)")
    async def sell(
        self,
        interaction: discord.Interaction,
        team: str,
        shares: app_commands.Range[int, 1, 100_000] | None = None,
    ) -> None:
        await self.trade(interaction, team, shares, selling=True)

    @buy.autocomplete("team")
    @sell.autocomplete("team")
    async def team_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        text = current.lower()
        hits = [t for t in TEAMS if text in t.abbrev.lower() or text in t.name.lower()]
        return [app_commands.Choice(name=f"{t.abbrev} · {t.name}", value=t.abbrev) for t in hits][
            :25
        ]

    async def trade(
        self, interaction: discord.Interaction, text: str, shares: int | None, *, selling: bool
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        reply = await self._trade(interaction, text, shares, selling=selling)
        await interaction.followup.send(reply, ephemeral=True)

    async def _trade(
        self, interaction: discord.Interaction, text: str, shares: int | None, *, selling: bool
    ) -> str:
        if (error := await self.member_error(interaction)) is not None:
            return error
        team = find_team(text)
        if team is None:
            return f"Unknown team {text!r}; use an abbreviation like CHI."
        try:
            if (reason := await self.closed(team.abbrev, datetime.now(UTC))) is not None:
                return f"{team.abbrev} isn't trading right now: {reason}."
            price = await self.current_prices()
        except httpx.HTTPError:
            return "Couldn't reach the NHL right now; try again in a minute."
        user = interaction.user.id
        try:
            if selling:
                sold, acct = await stocks.sell(self.bot.db, user, team.abbrev, shares, price)
                verb, count = "Sold", sold
            else:
                assert shares is not None
                acct = await stocks.buy(self.bot.db, user, team.abbrev, shares, price)
                verb, count = "Bought", shares
        except TradeError as exc:
            return str(exc)
        each = price[team.abbrev]
        return (
            f"{verb} {count} {team.abbrev} at {each} = {count * each} points. "
            f"Cash {acct.cash}, worth {acct.worth(price)}."
        )

    @group.command(name="portfolio", description="Your cash, shares and net worth")
    async def portfolio(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if (error := await self.member_error(interaction)) is not None:
            await interaction.followup.send(error, ephemeral=True)
            return
        try:
            price = await self.current_prices()
        except httpx.HTTPError:
            await interaction.followup.send("Couldn't reach the NHL; try again.", ephemeral=True)
            return
        acct = await stocks.account(self.bot.db, interaction.user.id, price)
        lines = holdings_lines(acct, price) or ["No shares yet: `/stocks buy`."]
        embed = discord.Embed(title="Your portfolio", colour=COLOUR)
        embed.add_field(name="Cash", value=str(acct.cash))
        embed.add_field(name="Net worth", value=str(acct.worth(price)))
        embed.add_field(name="Shares", value="\n".join(lines)[:1024], inline=False)
        embed.set_footer(
            text=f"Never worth less than {market.FLOOR}: you're topped up if you fall under."
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @group.command(name="leaderboard", description="Top traders by net worth")
    async def leaderboard(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        try:
            price = await self.current_prices()
        except httpx.HTTPError:
            await interaction.followup.send("Couldn't reach the NHL; try again.", ephemeral=True)
            return
        board = await stocks.leaderboard(self.bot.db, price)
        lines = [f"{i}. <@{user}> · **{worth}**" for i, (user, worth) in enumerate(board, 1)]
        embed = discord.Embed(
            title="Stock market leaderboard",
            description="\n".join(lines) or "No traders yet.",
            colour=COLOUR,
        )
        await interaction.followup.send(
            embed=embed, allowed_mentions=discord.AllowedMentions.none()
        )

    @group.command(name="prices", description="Every team's current price")
    async def prices(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            price = await self.current_prices()
        except httpx.HTTPError:
            await interaction.followup.send("Couldn't reach the NHL; try again.", ephemeral=True)
            return
        ranked = sorted(price.items(), key=lambda kv: (-kv[1], kv[0]))
        lines = [f"`{team}` **{p}**" for team, p in ranked]
        embed = discord.Embed(title="Team prices", description="\n".join(lines), colour=COLOUR)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @group.command(name="chart", description="A team's price chart")
    @app_commands.describe(team="Team abbreviation or name")
    async def chart_command(self, interaction: discord.Interaction, team: str) -> None:
        await self.show_ticker(interaction, team)

    @app_commands.command(name="ticker", description="A team's stock ticker, just for you")
    @app_commands.describe(team="Team abbreviation or name (default: this channel's team)")
    @app_commands.guild_only()
    async def ticker(self, interaction: discord.Interaction, team: str | None = None) -> None:
        await self.show_ticker(interaction, team)

    async def show_ticker(self, interaction: discord.Interaction, text: str | None) -> None:
        """The team's chart, visible only to the caller. Without a team, the
        channel's team (team categories); elsewhere the member is asked for one."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        found = find_team(text) if text else channel_team(interaction.channel)
        if found is None:
            message = (
                f"Unknown team {text!r}; use an abbreviation like CHI."
                if text
                else "Which team? Use `/ticker team:CHI` (or run it in a team's channel)."
            )
            await interaction.followup.send(message, ephemeral=True)
            return
        history = await stocks.history(self.bot.db, found.abbrev)
        if not history:
            await interaction.followup.send("No prices yet.", ephemeral=True)
            return
        png = await asyncio.to_thread(
            chart.render,
            found.abbrev,
            found.name,
            rgb(found),
            history,
            LOGO_DIR / f"{found.abbrev}.png",
            datetime.now(UTC),
        )
        embed, file = _ticker(found, png)
        await interaction.followup.send(embed=embed, file=file, ephemeral=True)

    chart_command.autocomplete("team")(team_autocomplete)
    ticker.autocomplete("team")(team_autocomplete)


def _message_in(stored: str | None, channel_id: int) -> int | None:
    if not stored:
        return None
    chan, msg = (int(x) for x in stored.split(":"))
    return msg if chan == channel_id else None


def _ticker(team: Team, png: bytes) -> tuple[discord.Embed, discord.File]:
    name = f"ticker-{team.abbrev.lower()}.png"
    embed = discord.Embed(colour=team.color)
    embed.set_image(url=f"attachment://{name}")
    return embed, discord.File(io.BytesIO(png), filename=name)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Stocks(bot))
