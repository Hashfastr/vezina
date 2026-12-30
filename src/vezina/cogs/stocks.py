"""Stocks game cog: /stocks commands, /leaderboard and the #tickers board.

Prices follow the standings (stocks.market.prices): every standings refresh
(cogs.standings dispatches `standings_updated`) reprices the teams, records
the ones that changed. Standings missing a team (a row the API sent malformed
is skipped, see nhl.models.parse_standings) are ignored: without it the lowest
points, and so every price, could jump for one refresh.
Each team has one message in #tickers, stored in kv `stocks:ticker:<TEAM>` as
"channel_id:message_id" and edited in place. A ticker is redrawn when its
price history changed since it was drawn (services.render_state, kv
`stocks:ticker_drawn:<TEAM>`), and at most STALE_REDRAWS per repricing of
those whose drawing is older than REDRAW_AFTER, so its chart still runs close
to now without 32 attachment edits back to back (Discord 429s) when they all
expire together. /setup checks the messages still exist (one history read) and
reposts missing ones; /refresh redraws them all.

Trading needs a finished onboarding and follows stocks.market's rules: closed
on a team from its puck drop until the standings count the result, and on
every team while a floor team's game is. Each repricing keeps the latest
games_played and when they were seen (kv GAMES_PLAYED) and, for every game
that has started, the count before it (kv PREGAME_GP, market.note_pregame). A
finished game is followed for ENDED_WINDOW after its puck drop, archived or
not, so a game that ended while the bot was offline stays closed too; while
the standings can't be fetched, the window runs from the last standings seen
instead of now, so a long outage keeps the game closed rather than reopening
it at a price without its result. A game that ended before the bot ever saw
the standings can't be told apart and doesn't close.

The daily income (vezina-cn3): `income_loop` checks every INCOME_MINUTES
whether a payday (9:00 Mountain time, stocks.market.paydays) is due and pays
it (stocks.store.pay_income, once per day; days missed while offline are paid
at the next start).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.db import Database
from vezina.games import store as games
from vezina.games.lifecycle import State
from vezina.games.render import LOGO_DIR
from vezina.games.store import GameRow
from vezina.nhl.models import FINAL_STATES, StandingRow
from vezina.nhl.teams import TEAMS, Team, find_team
from vezina.onboarding.store import onboarding_error
from vezina.parlays import store as bets
from vezina.services import render_state
from vezina.services.choices import team_autocomplete
from vezina.services.cogs import loaded_cog
from vezina.services.cooldowns import per_member
from vezina.services.guild import live_text_channel, main_guild
from vezina.services.loops import survive
from vezina.services.refs import format_ref, message_in
from vezina.services.replies import answer, refuse
from vezina.services.text import EMBED_FIELD_MAX, NHL_DOWN
from vezina.stocks import chart, market
from vezina.stocks import store as stocks
from vezina.stocks.store import TradeError

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
BACKFILLED = "stocks:backfilled"  # set once the past prices were loaded
BACKFILL_DAYS = 14
# JSON {"at": when seen, "teams": {team: games_played}} of the latest standings
# (a value stored by an older version is a bare {team: games_played}: no time)
GAMES_PLAYED = "stocks:games_played"
PREGAME_GP = "stocks:gp_before"  # JSON {game_id: {team: games_played before the game}}
ENDED_WINDOW = timedelta(hours=12)  # finished games are followed this long after puck drop
REDRAW_AFTER = timedelta(hours=24)  # redraw unchanged tickers this often anyway
STALE_REDRAWS = 3  # unchanged tickers past REDRAW_AFTER redrawn per repricing, at most
COLOUR = 0x4B5260
INCOME_MINUTES = 1  # how often income_loop checks for a payday due
# /leaderboard's footer: with [parlays] enabled; off, with open bets left on
# the board (they wait in the database and count at their stake); off and none
# (no betting words then)
LEADERBOARD_OPEN_BETS = (
    "Net worth in points: cash, shares at current prices and open bets at their stake."
)
LEADERBOARD_BETTING = f"{LEADERBOARD_OPEN_BETS} Bets: profit from settled bets."
LEADERBOARD_STOCKS = "Net worth in points: cash and shares at current prices."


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


async def started_games(
    db: Database, now: datetime, standings_at: datetime | None = None
) -> list[GameRow]:
    """Regular-season games whose puck-drop time has passed: every active one,
    plus the final or archived ones that started within ENDED_WINDOW of now, or
    of `standings_at` (when the latest standings were seen) if that is earlier:
    while the standings can't be fetched, a finished game can't be counted."""
    seen_until = now if standings_at is None else min(now, standings_at)
    active = [g for g in await games.list_active(db) if g.start_utc <= now]
    seen = {g.game_id for g in active}
    recent = await games.in_states(db, games.FINISHED, seen_until - ENDED_WINDOW, now)
    started = active + [g for g in recent if g.game_id not in seen]
    return [g for g in started if market.counted_by_standings(g)]


def _json(raw: str | None) -> Any:
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def load_games_played(raw: str | None) -> tuple[dict[str, int] | None, datetime | None]:
    """(games_played by team, when seen) from the GAMES_PLAYED kv value; a value
    stored before it carried the time is a bare {team: games_played}."""
    data = _json(raw)
    if not isinstance(data, dict):
        return None, None
    if not isinstance(data.get("teams"), dict):
        return data, None
    try:
        return data["teams"], datetime.fromisoformat(data["at"])
    except (KeyError, TypeError, ValueError):
        return data["teams"], None


def holdings_lines(acct: stocks.Account, price: dict[str, int]) -> list[str]:
    return [
        f"`{team}` {shares} x {price.get(team, 1)} = **{shares * price.get(team, 1)}**"
        for team, shares in sorted(acct.holdings.items())
    ]


async def chart_png(team: Team, history: Sequence[tuple[datetime, int]], now: datetime) -> bytes:
    """The team's price chart (stocks.chart.render, off the event loop)."""
    logo = LOGO_DIR / f"{team.abbrev}.png"
    return await asyncio.to_thread(
        chart.render, team.abbrev, team.name, team.rgb, history, logo, now
    )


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
    """/setup step: check every ticker message still exists, reposting the
    missing ones. The standings step just before already dispatched a
    repricing (standings_updated), so the standings are fetched here only when
    no price exists yet (first run: prices, past prices and every ticker)."""
    cog: Stocks | None = loaded_cog(bot, "Stocks")
    if cog is None:
        return None
    if not await stocks.latest_prices(bot.db):
        try:
            rows = await bot.nhl.standings()
        except httpx.HTTPError as exc:
            return f"Stock tickers skipped: {exc}"
        return f"Stock tickers: {(await cog.reprice(rows, verify=True)).summary()}."
    async with cog.lock:  # after a repricing in progress
        drawn = await cog.update_tickers(guild, verify=True)
    return f"Stock tickers: {drawn} tickers redrawn."


class Stocks(commands.Cog):
    setup_steps = ((40, tickers_step),)  # run by /setup, see cogs.setup.collect_steps
    group = app_commands.Group(
        name="stocks", description="Trade fake points on team stocks", guild_only=True
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.lock = asyncio.Lock()  # one repricing / ticker update at a time
        self.backfill_lock = asyncio.Lock()  # one backfill (it makes ~14 API calls)
        self.games_played_lock = asyncio.Lock()  # GAMES_PLAYED / PREGAME_GP updates

    async def cog_load(self) -> None:
        self.income_loop.start()

    async def cog_unload(self) -> None:
        self.income_loop.cancel()

    # ---- the daily income ------------------------------------------------

    @tasks.loop(minutes=INCOME_MINUTES)
    @survive
    async def income_loop(self) -> None:
        await self.pay_income(datetime.now(UTC))

    @income_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def pay_income(self, now: datetime) -> None:
        """Pay every payday due by `now` (stocks.store.pay_income)."""
        for day, accounts in await stocks.pay_income(self.bot.db, now):
            log.info(
                "daily income for %s: %d points to %d accounts",
                day,
                market.DAILY_INCOME,
                accounts,
            )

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
        (backfill_once), note the games_played (see closed), record changed
        prices, and update the tickers (see update_tickers for `force` and
        `verify`). Standings missing a team change nothing (market.complete_prices)."""
        price = market.complete_prices(rows)
        if not price:
            if rows:
                teams = f"{len(rows)} of {len(TEAMS)} teams"
                log.warning("stocks: the standings list %s; not repriced", teams)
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
            # the counts after the prices: a game counted (trading reopens, see
            # closed) must never be traded at the price from before it
            await self.games_played(now, {r.abbrev: r.games_played for r in rows})
            guild = main_guild(self.bot)
            drawn = 0
            if guild is not None:
                drawn = await self.update_tickers(guild, now, force=force, verify=verify)
        return Repriced(changed, backfilled, drawn)

    async def backfill_once(self, today: date | None = None) -> int:
        """Load the last BACKFILL_DAYS of daily standings into the price history,
        once (kv BACKFILLED). Each day's prices are stamped at noon UTC. Returns
        how many price points were added (0 when already done). A day the API
        refuses (4xx) is skipped; other httpx errors propagate and leave it to
        be retried. Concurrent calls wait for the first one."""
        if await self.bot.db.kv_get(BACKFILLED):
            return 0
        async with self.backfill_lock:
            if await self.bot.db.kv_get(BACKFILLED):
                return 0  # done while this call waited
            today = today or datetime.now(UTC).date()
            days = []
            for back in range(BACKFILL_DAYS, 0, -1):
                day = today - timedelta(days=back)
                try:
                    rows = await self.bot.nhl.standings(day)
                except httpx.HTTPStatusError as exc:
                    if not 400 <= exc.response.status_code < 500:
                        raise
                    log.warning("stocks backfill: skipping %s: %s", day, exc)
                    continue
                if price := market.complete_prices(rows):
                    days.append((datetime.combine(day, time(12), tzinfo=UTC), price))
            async with self.lock:
                added = await stocks.backfill(self.bot.db, days)
                await self.bot.db.kv_set(BACKFILLED, today.isoformat())
        return added

    async def games_played(
        self, now: datetime, fresh: Mapping[str, int] | None = None
    ) -> tuple[list[GameRow], dict[str, dict[str, int]], dict[str, int]]:
        """Note the games_played before each started game (market.note_pregame) and,
        given `fresh` standings counts, store them as the latest, seen `now`.
        Returns (started games, {game_id: {team: count before}}, latest counts)."""
        db = self.bot.db
        async with self.games_played_lock:
            snapshot, snapshot_at = load_games_played(await db.kv_get(GAMES_PLAYED))
            standings_at = now if fresh is not None else snapshot_at
            started = await started_games(db, now, standings_at)
            old = _json(await db.kv_get(PREGAME_GP)) or {}
            notes = market.note_pregame(old, started, snapshot, fresh, snapshot_at)
            if notes != old:
                await db.kv_set(PREGAME_GP, json.dumps(notes, sort_keys=True))
            if fresh is not None:  # every time: `at` is when the standings were last seen
                latest = {"at": now.isoformat(), "teams": dict(fresh)}
                await db.kv_set(GAMES_PLAYED, json.dumps(latest, sort_keys=True))
        return started, notes, dict(fresh if fresh is not None else snapshot or {})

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
        since they were drawn, plus up to STALE_REDRAWS of those drawn
        REDRAW_AFTER ago or more (every one with `force`). With `verify`, stored
        messages are checked to still exist and reposted if not. Returns how many
        were posted or edited."""
        channel = live_text_channel(guild, names.TICKERS)
        if channel is None:
            return 0
        db = self.bot.db
        now = now or datetime.now(UTC)
        stored = {
            t.abbrev: message_in(await db.kv_get(ticker_key(t.abbrev)), channel.id) for t in TEAMS
        }
        if verify:
            present = await existing_messages(channel, [m for m in stored.values() if m])
            stored = {team: m if m in present else None for team, m in stored.items()}
        histories = await stocks.histories(db)
        done = 0
        stale_left = STALE_REDRAWS  # the rest wait for the next repricings: spread out
        for team in TEAMS:
            message_id = stored[team.abbrev]
            history = histories.get(team.abbrev)
            if not history:
                continue
            fp = render_state.fingerprint(history)
            drawn = await render_state.last_drawn(db, drawn_key(team.abbrev))
            if message_id is not None and not force and drawn is not None and drawn[0] == fp:
                if now - drawn[1] < REDRAW_AFTER:
                    continue
                if stale_left <= 0:
                    continue
                stale_left -= 1
            png = await chart_png(team, history, now)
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
        await self.bot.db.kv_set(ticker_key(team.abbrev), format_ref(channel.id, message.id))

    # ---- trading checks ---------------------------------------------------

    async def closed(self, team: str, now: datetime) -> str | None:
        """Why `team` can't trade now (stocks.market.closed_reason), or None:
        its own games and those of the floor teams (market.floor_teams) count.

        A finished game counts once the team's latest standings games_played
        is past its count before the game. An archived game the bot never saw
        final is checked against the feed: it may have been postponed."""
        started, notes, latest = await self.games_played(now)
        floor = market.floor_teams(await self.current_prices())
        for row in started:
            playing = {row.away, row.home}
            subjects = [team] if team in playing else sorted(playing & floor)
            if not subjects:
                continue
            before = notes.get(str(row.game_id), {})
            counted = all(s not in before or latest.get(s, 0) > before[s] for s in subjects)
            over = market.ended(row)
            if row.state == State.ARCHIVED and not over and counted:
                continue
            pbp = None
            if not over:
                try:
                    pbp = await self.bot.nhl.play_by_play(row.game_id)
                except httpx.HTTPError:
                    return "the game feed is unavailable; try again in a moment"
                if row.state == State.ARCHIVED:
                    if pbp.state not in FINAL_STATES:
                        continue  # archived without being played
                    over = True
            if reason := market.closed_reason(market.GameNow(over, counted, pbp)):
                if team in playing:
                    return reason
                moves = "lowest-priced, so its result moves every price"
                return f"{subjects[0]} ({moves}) is playing: {reason}"
        return None

    # ---- commands -----------------------------------------------------------

    @group.command(name="buy", description="Buy shares of a team")
    @app_commands.autocomplete(team=team_autocomplete)
    @app_commands.describe(team="Team abbreviation or name", shares="How many shares")
    async def buy(
        self,
        interaction: discord.Interaction,
        team: str,
        shares: app_commands.Range[int, 1, 100_000],
    ) -> None:
        await self.trade(interaction, team, shares, selling=False)

    @group.command(name="sell", description="Sell shares of a team (all if no amount)")
    @app_commands.autocomplete(team=team_autocomplete)
    @app_commands.describe(team="Team abbreviation or name", shares="How many (default: all)")
    async def sell(
        self,
        interaction: discord.Interaction,
        team: str,
        shares: app_commands.Range[int, 1, 100_000] | None = None,
    ) -> None:
        await self.trade(interaction, team, shares, selling=True)

    async def trade(
        self, interaction: discord.Interaction, text: str, shares: int | None, *, selling: bool
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        reply = await self._trade(interaction, text, shares, selling=selling)
        await interaction.followup.send(reply, ephemeral=True)

    async def _trade(
        self, interaction: discord.Interaction, text: str, shares: int | None, *, selling: bool
    ) -> str:
        if (error := await onboarding_error(self.bot.db, interaction.user.id)) is not None:
            return error
        team = find_team(text)
        if team is None:
            return f"Unknown team {text!r}; use an abbreviation like CHI."
        try:
            if (reason := await self.closed(team.abbrev, datetime.now(UTC))) is not None:
                return f"{team.abbrev} isn't trading right now: {reason}."
            price = await self.current_prices()  # after: never a price from before a count
        except httpx.HTTPError:
            return NHL_DOWN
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
    @app_commands.describe(public="Post it in the channel for everyone (default: only you)")
    async def portfolio(self, interaction: discord.Interaction, public: bool = False) -> None:
        await interaction.response.defer(ephemeral=not public, thinking=True)
        if (error := await onboarding_error(self.bot.db, interaction.user.id)) is not None:
            await refuse(interaction, public, error)
            return
        try:
            price = await self.current_prices()
        except httpx.HTTPError:
            await refuse(interaction, public, NHL_DOWN)
            return
        acct = await stocks.account(self.bot.db, interaction.user.id)
        lines = holdings_lines(acct, price) or ["No shares yet: `/stocks buy`."]
        title = f"{interaction.user.display_name}'s portfolio" if public else "Your portfolio"
        embed = discord.Embed(title=title, colour=COLOUR)
        embed.add_field(name="Cash", value=str(acct.cash))
        embed.add_field(name="Net worth", value=str(acct.worth(price)))
        if acct.open_stakes:  # counted in net worth at their stake
            embed.add_field(name="Open bets", value=f"{acct.open_stakes} staked")
        embed.add_field(name="Shares", value="\n".join(lines)[:EMBED_FIELD_MAX], inline=False)
        embed.set_footer(
            text=f"Everyone gets {market.DAILY_INCOME} points every day at 9 AM Mountain time."
        )
        await answer(interaction, public, embed=embed)

    @app_commands.command(name="leaderboard", description="Top members by net worth")
    @app_commands.guild_only()
    async def leaderboard(self, interaction: discord.Interaction) -> None:
        """The one leaderboard of the points stocks and bets share (vezina-l09):
        net worth (stocks.store.Account.worth: cash, shares at current prices,
        open bets at their stake), and each member's betting profit with
        [parlays] enabled (read from the database: the parlays cog needn't be
        loaded). Off, the footer mentions open bets only when a member on the
        board has some left over."""
        await interaction.response.defer(thinking=True)  # public: the board is for everyone
        try:
            embed = await self.leaderboard_embed()
        except httpx.HTTPError:
            await refuse(interaction, True, NHL_DOWN)
            return
        await answer(interaction, True, embed=embed)

    async def leaderboard_embed(self) -> discord.Embed:
        """/leaderboard's board (the !leaderboard macro's too); raises
        httpx.HTTPError when the NHL can't be reached for the prices."""
        price = await self.current_prices()
        db = self.bot.db
        board = await stocks.leaderboard(db, price)
        betting = self.bot.config.parlays.enabled
        profits = await bets.profits(db) if betting else {}
        lines = []
        for i, (user, worth) in enumerate(board, 1):
            line = f"{i}. <@{user}> · **{worth}**"
            if betting:
                line += f" · bets {profits.get(user, 0):+d}"
            lines.append(line)
        embed = discord.Embed(
            title="Leaderboard", description="\n".join(lines) or "No players yet.", colour=COLOUR
        )
        if betting:
            footer = LEADERBOARD_BETTING
        else:
            staked = await bets.open_stakes_by_user(db)
            footer = (
                LEADERBOARD_OPEN_BETS
                if any(user in staked for user, _ in board)
                else LEADERBOARD_STOCKS
            )
        embed.set_footer(text=footer)
        return embed

    @group.command(name="chart", description="A team's price chart")
    @per_member()
    @app_commands.autocomplete(team=team_autocomplete)
    @app_commands.describe(team="Team abbreviation or name")
    async def chart_command(self, interaction: discord.Interaction, team: str) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)  # only the caller's
        found = find_team(team)
        if found is None:
            message = f"Unknown team {team!r}; use an abbreviation like CHI."
            await interaction.followup.send(message, ephemeral=True)
            return
        history = await stocks.history(self.bot.db, found.abbrev)
        if not history:
            await interaction.followup.send("No prices yet.", ephemeral=True)
            return
        embed, file = _ticker(found, await chart_png(found, history, datetime.now(UTC)))
        await interaction.followup.send(embed=embed, file=file, ephemeral=True)


def _ticker(team: Team, png: bytes) -> tuple[discord.Embed, discord.File]:
    name = f"ticker-{team.abbrev.lower()}.png"
    embed = discord.Embed(colour=team.color)
    embed.set_image(url=f"attachment://{name}")
    return embed, discord.File(io.BytesIO(png), filename=name)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Stocks(bot))
