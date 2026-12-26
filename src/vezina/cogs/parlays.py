"""Parlays and straight bets: the commands, odds refreshes and settlement
(epic vezina-dp1).

Loaded only with [parlays] enabled (vezina-cdq): off, there are no /parlay or
/balance commands, no loops and no odds cache (bot.odds_db is None); open
bets wait in the database and the first sweep once it is back on settles them
(or voids them, past void_after_hours).

- Commands (vezina-dp1.7): /parlay odds | place | open | history |
  leaderboard, /balance, and the moderators' /parlay void | status. Member
  commands answer only the caller unless `public` (posted in the channel,
  mentioning no one; a refusal stays private). Placing and the wallet need a
  finished onboarding (cogs.stocks.onboarding_error). /parlay place takes
  MAX_LEGS leg options, autocompleted from the cached odds of games not
  started (vezina.parlays.offers: the value is a key, decoded and priced again
  from the odds of the moment), then an ephemeral confirmation (SlipConfirm,
  the author's only, CONFIRM_SECONDS): Confirm checks everything again; a
  moved price shows the new slip to confirm instead of placing, a moved line
  is refused (the member starts over).
- Player props (vezina-bra): /parlay props shows one game's (fetched on
  request from The Odds API, within its budget: OddsService.fresh_props);
  the leg autocomplete offers the cached ones once they are fetched, and
  placing a prop leg prices it again from them (refreshed when stale). A
  prop is graded from the NHL's boxscore once the game is official
  (vezina.parlays.settlement.props_ready), fetched only then.

- `odds_loop` (every ODDS_MINUTES): a scheduled odds refresh when one is due
  (vezina.odds.service: game days only, within the monthly budget) and
  pruning of past events from the odds cache. `self.odds` is the odds
  service: its `fresh_quotes()` (prices, refreshed on demand) and
  `status()` / `status_lines()` are for the commands.
- Settlement: when the games cog dispatches GAME_FINAL (on_game_final), and
  a sweep every SWEEP_MINUTES (`settle_loop`: restarts, missed events,
  postponed games, games never final), every ungraded leg of a started game
  is graded from the NHL's result (vezina.parlays.settlement) and every bet
  touched is settled (vezina.parlays.store; idempotent: a bet pays once).
  A public slip (parlays.message) is edited with each leg's mark and the
  result; a private bet's owner gets a DM when it settles ([parlays]
  dm_results). Discord failures are logged, never raised. Payouts and
  automatic voids are journaled (vezina.modlog.record, no #mod-log line).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from vezina.cogs.stocks import Stocks, onboarding_error
from vezina.config import MAX_LEGS
from vezina.modlog import record
from vezina.nhl.models import FINAL_STATES, ScheduledGame
from vezina.nhl.teams import BY_ABBREV, find_team
from vezina.odds.providers import NHLGame
from vezina.odds.service import OddsService, status_lines
from vezina.parlays import offers, settlement, store
from vezina.parlays.offers import Offer
from vezina.parlays.rules import VOID, GameStats, Limits, Selection, Slip, slip_error
from vezina.parlays.settlement import GameResult
from vezina.parlays.store import BetError, Parlay
from vezina.parlays.view import (
    EMBED_BUDGET,
    age_text,
    bets_embed,
    preview_embed,
    record_text,
    result_text,
    settled_text,
    slip_embed,
    voided_text,
)
from vezina.permissions import moderator_only
from vezina.services.choices import MAX_CHOICES, team_autocomplete
from vezina.services.cooldowns import per_member
from vezina.services.loops import survive
from vezina.services.refs import parse_ref
from vezina.services.replies import answer, refuse
from vezina.services.text import EMBED_FIELD_MAX, NO_PINGS
from vezina.stocks import store as stocks

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
ODDS_MINUTES = 5
SWEEP_MINUTES = 5
ODDS_WINDOW = timedelta(hours=36)  # /parlay odds shows the games starting this soon
CONFIRM_SECONDS = 180  # a slip's Confirm / Cancel buttons work this long
COLOUR = discord.Colour.blurple()
NHL_DOWN = "Couldn't reach the NHL right now; try again in a minute."
PUBLIC = "Post it in the channel for everyone (default: only you)"
LEG = "A bet: type a team (or a player, once /parlay props showed the game's), then pick one"
PROPS_WINDOW = timedelta(hours=36)  # /parlay props lists the games starting this soon
PICK_GAME = "Pick a game from the list (type a team)."


class ResultUnavailable(Exception):
    """The NHL's result of a game can't be read right now."""


@dataclass(frozen=True)
class Prepared:
    """A slip priced from the odds of the moment, or why it can't be placed."""

    slip: Slip | None
    error: str | None
    age: timedelta | None  # how old the prices are


def locked(slip: Slip) -> tuple[tuple[int, object, int], ...]:
    """What the member confirms: each leg's game, pick (line included) and price."""
    return tuple((leg.game_id, leg.selection, leg.odds_milli) for leg in slip.legs)


class SlipConfirm(discord.ui.View):
    """The Confirm / Cancel buttons under a slip's ephemeral confirmation:
    the author's only, CONFIRM_SECONDS long (then disabled)."""

    def __init__(
        self,
        cog: Parlays,
        command: discord.Interaction,
        stake: int,
        keys: Sequence[str],
        slip: Slip,
        public: bool,
    ) -> None:
        super().__init__(timeout=CONFIRM_SECONDS)
        self.cog = cog
        self.command = command  # the /parlay place interaction (its message)
        self.author_id = command.user.id
        self.stake = stake
        self.keys = tuple(keys)
        self.slip = slip  # as last shown
        self.public = public
        self.lock = asyncio.Lock()  # one click at a time
        self.finished = False  # placed, cancelled, refused or expired

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        if interaction.user.id == self.author_id:
            return True
        await interaction.response.send_message(
            "Only the member who made this slip can confirm it.", ephemeral=True
        )
        return False

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success)
    async def confirm_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button[SlipConfirm]
    ) -> None:
        await self.cog.confirm(self, interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button[SlipConfirm]
    ) -> None:
        await interaction.response.defer()  # a slow Confirm may hold the lock
        async with self.lock:
            if self.finished:
                return
            self.finish()
            await interaction.edit_original_response(
                content="Cancelled: nothing was placed.", embed=None, view=None
            )

    def finish(self) -> None:
        self.finished = True
        self.stop()

    async def on_timeout(self) -> None:
        async with self.lock:
            if self.finished:
                return
            self.finished = True
            for item in self.children:
                if isinstance(item, discord.ui.Button):
                    item.disabled = True
            with contextlib.suppress(discord.HTTPException):
                await self.command.edit_original_response(
                    content="Expired: nothing was placed.", view=self
                )


class Parlays(commands.Cog):
    group = app_commands.Group(
        name="parlay",
        description="Bet points on NHL games: single bets and parlays",
        guild_only=True,
    )

    def __init__(self, bot: Vezina, odds: OddsService | None = None) -> None:
        self.bot = bot
        if odds is None:
            if bot.odds_db is None:  # bot.setup_hook opens it with [parlays] enabled
                raise RuntimeError("the odds cache isn't open: is [parlays] enabled?")
            odds = OddsService(bot.config, bot.db, bot.odds_db, rosters=bot.nhl.roster)
        self.odds = odds
        self.settle_lock = asyncio.Lock()  # one settlement pass at a time
        self.background_refresh: asyncio.Task[None] | None = None  # for the autocomplete

    async def cog_load(self) -> None:
        self.odds_loop.start()
        self.settle_loop.start()

    async def cog_unload(self) -> None:
        self.odds_loop.cancel()
        self.settle_loop.cancel()
        if self.background_refresh is not None:
            self.background_refresh.cancel()
        await self.odds.close()

    # ---- loops -------------------------------------------------------------

    @tasks.loop(minutes=ODDS_MINUTES)
    @survive
    async def odds_loop(self) -> None:
        now = datetime.now(UTC)
        await self.odds.scheduled_refresh(now)
        await self.odds.prune(now)

    @tasks.loop(minutes=SWEEP_MINUTES)
    @survive
    async def settle_loop(self) -> None:
        await self.sweep()

    @odds_loop.before_loop
    @settle_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_game_final(self, game_id: int) -> None:
        """cogs.games' GAME_FINAL: grade the game's legs now."""
        try:
            async with self.settle_lock:
                await self.settle_game(game_id, datetime.now(UTC))
        except Exception:
            log.exception("settling bets on game %s failed", game_id)

    # ---- settlement --------------------------------------------------------

    async def sweep(self, now: datetime | None = None) -> None:
        """Grade every started game's pending legs, then settle any bet left
        decided but open (a restart between grading and settling)."""
        now = now or datetime.now(UTC)
        async with self.settle_lock:
            for game_id in await store.pending_games(self.bot.db, now):
                try:
                    await self.settle_game(game_id, now)
                except Exception:
                    log.exception("settling bets on game %s failed", game_id)
            for parlay_id in await store.ready_to_settle(self.bot.db):
                await self.settle(parlay_id, now)

    async def result(self, game_id: int) -> GameResult | None:
        """The game's result, or None if the NHL has no such game (404).
        Raises ResultUnavailable when it can't be read now."""
        try:
            result = settlement.game_result(await self.bot.nhl.landing(game_id))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise ResultUnavailable(repr(exc)) from exc
        except httpx.HTTPError as exc:
            raise ResultUnavailable(repr(exc)) from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise ResultUnavailable(f"unreadable: {exc!r}") from exc
        if result.game_id != game_id:
            raise ResultUnavailable(f"the NHL sent game {result.game_id} for {game_id}")
        return result

    async def player_stats(self, game_id: int, result: GameResult) -> GameStats | None:
        """The final game's player stats for its props (the boxscore, and the
        landing's scoring summary), or None when the NHL has none or they are
        unreadable: the legs wait for a later pass (and void after
        void_after_hours). Raises ResultUnavailable when the boxscore can't be
        fetched now: the legs wait, however late."""
        if result.goals is None:
            log.warning("game %s: no readable scoring summary for its props", game_id)
            return None
        try:
            boxscore = await self.bot.nhl.boxscore(game_id)
            if boxscore.get("id") != game_id or boxscore.get("gameState") not in FINAL_STATES:
                raise ValueError(f"boxscore of game {boxscore.get('id')}, not final")
            if result.state == settlement.OFFICIAL and boxscore["gameState"] != result.state:
                raise ValueError("boxscore not yet official")
            return settlement.game_stats(boxscore, result.goals)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise ResultUnavailable(repr(exc)) from exc
            log.warning("game %s: no boxscore for its props: %r", game_id, exc)
        except httpx.HTTPError as exc:
            raise ResultUnavailable(repr(exc)) from exc
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            log.warning("game %s: unreadable boxscore for its props: %r", game_id, exc)
        return None

    async def settle_game(self, game_id: int, now: datetime) -> None:
        """Grade the game's pending legs, then settle and show each bet touched.
        The boxscore is read only when a player prop is ready to grade."""
        db = self.bot.db
        legs = await store.pending_legs(db, game_id)
        if not legs:
            return
        try:
            result = await self.result(game_id)
        except ResultUnavailable as exc:  # the next sweep tries again
            log.warning("NHL result of game %s unavailable: %s", game_id, exc)
            return
        stats = None
        props_wait = False
        if result is not None and any(
            p.leg.selection.is_prop and settlement.props_ready(result, p.leg.start, now)
            for p in legs
        ):
            try:
                stats = await self.player_stats(game_id, result)
            except ResultUnavailable as exc:  # its props wait for the next sweep
                log.warning("game %s: boxscore unavailable for its props: %s", game_id, exc)
                props_wait = True
        void_after = timedelta(hours=self.bot.config.parlays.void_after_hours)
        touched: list[int] = []
        for placed in legs:
            if props_wait and placed.leg.selection.is_prop:
                continue
            verdict = settlement.leg_verdict(placed.leg, result, now, void_after, stats)
            if verdict is None:
                continue
            grade, void_reason = verdict
            if not await store.grade_leg(db, placed.parlay_id, placed.leg_no, grade, at=now):
                continue
            if grade == VOID:
                record(
                    self.bot,
                    "parlay_leg_void",
                    parlay_id=placed.parlay_id,
                    leg_no=placed.leg_no,
                    game_id=game_id,
                    reason=void_reason,
                )
            if placed.parlay_id not in touched:
                touched.append(placed.parlay_id)
        for parlay_id in touched:
            await self.settle(parlay_id, now)

    async def settle(self, parlay_id: int, now: datetime) -> None:
        """Settle the bet if its legs decide it (paid once), then show it: the
        public slip edited, or the owner DM'd when a private bet settles."""
        settled = await store.settle(self.bot.db, parlay_id, at=now)
        parlay = settled or await store.get(self.bot.db, parlay_id)
        if parlay is None:
            return
        if settled is not None:
            record(
                self.bot,
                "parlay_settled",
                parlay_id=parlay.id,
                user_id=parlay.user_id,
                status=parlay.status,
                stake=parlay.stake,
                payout=parlay.payout,
                legs=len(parlay.legs),
            )
        if parlay.message:
            await self.edit_slip(parlay)
        elif settled is not None and self.bot.config.parlays.dm_results:
            await self.dm_result(parlay)

    async def edit_slip(self, parlay: Parlay) -> None:
        """Redraw a public slip; a deleted message or channel is skipped."""
        ref = parse_ref(parlay.message)
        if ref is None:
            return
        channel_id, message_id = ref
        try:
            channel = self.bot.get_partial_messageable(channel_id)
            await channel.get_partial_message(message_id).edit(embed=slip_embed(parlay))
        except Exception as exc:  # a Discord or network failure: settlement goes on
            log.info("couldn't update the slip of bet %s: %r", parlay.id, exc)

    async def dm_result(self, parlay: Parlay) -> None:
        """Tell the owner of a private bet how it went."""
        await self.dm(parlay, settled_text(parlay))

    async def dm(self, parlay: Parlay, text: str) -> None:
        """DM the bet's owner `text` and its slip; closed DMs (any failure) are
        skipped: settlement and voids go on."""
        try:
            user = self.bot.get_user(parlay.user_id) or await self.bot.fetch_user(parlay.user_id)
            await user.send(text, embed=slip_embed(parlay))
        except Exception as exc:
            log.info("couldn't DM %s about bet %s: %r", parlay.user_id, parlay.id, exc)

    # ---- placing ---------------------------------------------------------

    def limits(self) -> Limits:
        return Limits.of(self.bot.config.parlays)

    async def nhl_games(self, offered: Sequence[Offer]) -> dict[int, ScheduledGame]:
        """The NHL's schedule entries of the offers' games (their state and
        start): this week's schedule, plus the day of any game it misses."""
        found = {g.id: g for g in await self.bot.nhl.schedule()}
        missing = {
            o.start.astimezone(offers.EASTERN).date() for o in offered if o.game_id not in found
        }
        for day in sorted(missing):
            found.update({g.id: g for g in await self.bot.nhl.schedule(day)})
        return found

    async def offered_now(
        self, picks: Sequence[tuple[int, Selection]], now: datetime
    ) -> tuple[list[Offer], str | None, timedelta | None]:
        """What the picks can be priced from now: the game markets (only if a
        pick is one) and each picked game's player props, each refreshed
        first when stale and allowed; why some couldn't be (member-facing),
        and how old the oldest prices are."""
        offered: list[Offer] = []
        problems: list[str] = []
        ages: list[timedelta] = []
        if any(not selection.is_prop for _, selection in picks):
            board = await self.odds.fresh_quotes(now)
            offered += offers.offers(board.quotes)
            problems += [board.problem] if board.problem else []
            ages += [age] if (age := board.age(now)) is not None else []
        prop_games = sorted({game_id for game_id, selection in picks if selection.is_prop})
        if prop_games:
            upcoming = {g.game_id: g for g in await self.odds.nhl_games(now)}
            for game_id in prop_games:
                if (game := upcoming.get(game_id)) is None:
                    continue  # not an NHL game any more: not on offer
                props = await self.odds.fresh_props(game, now)
                offered += offers.prop_offers(props.quotes)
                problems += [props.problem] if props.problem else []
                ages += [age] if (age := props.age(now)) is not None else []
        return offered, " ".join(dict.fromkeys(problems)) or None, max(ages, default=None)

    async def prepare(
        self, user_id: int, stake: int, keys: Sequence[str], now: datetime
    ) -> Prepared:
        """Price the picked legs from the odds of the moment (refreshed first
        when stale and allowed) and check the slip against every rule."""
        picks = []
        for n, key in enumerate(keys, 1):
            parsed = offers.parse_key(key)
            if parsed is None:
                return Prepared(None, f"Leg {n}: pick a bet from the list (type a team).", None)
            picks.append(parsed)
        offered, problem, age = await self.offered_now(picks, now)
        chosen: list[Offer] = []
        for n, (game_id, selection) in enumerate(picks, 1):
            offer = offers.find(offered, game_id, selection)
            if offer is None:
                why = f" {problem}" if problem else ""
                return Prepared(
                    None,
                    f"Leg {n} isn't on offer any more (its game started, its line "
                    f"moved or its odds are too old); pick it again.{why}",
                    age,
                )
            chosen.append(offer)
        try:
            games = await self.nhl_games(chosen)
        except httpx.HTTPError:
            return Prepared(None, NHL_DOWN, age)
        legs = tuple(
            o.leg(games[o.game_id].start_utc if o.game_id in games else o.start) for o in chosen
        )
        slip = Slip(legs, stake)
        db = self.bot.db
        account = await stocks.account(db, user_id)  # opens it: placing needs it
        error = slip_error(
            slip,
            now=now,
            cash=account.cash,
            open_count=len(await store.open_for(db, user_id)),
            game_states={game_id: g.state for game_id, g in games.items()},
            limits=self.limits(),
        )
        if error is not None and problem:
            error = f"{error} {problem}"
        return Prepared(slip if error is None else None, error, age)

    def preview(self, view: SlipConfirm, age: timedelta | None, note: str | None) -> discord.Embed:
        return preview_embed(
            view.slip, max_payout=self.bot.config.parlays.max_payout, age=age, note=note
        )

    async def confirm(self, view: SlipConfirm, interaction: discord.Interaction) -> None:
        """Confirm: check the slip again and place it. A price that moved since
        it was shown shows the slip again to confirm; a moved line is refused
        (its leg isn't on offer any more: the member starts over)."""
        await interaction.response.defer()  # the checks may refresh the odds
        async with view.lock:
            if view.finished:
                return
            now = datetime.now(UTC)
            prepared = await self.prepare(view.author_id, view.stake, view.keys, now)
            if prepared.slip is None:
                view.finish()
                await interaction.edit_original_response(
                    content=f"Not placed: {prepared.error}", embed=None, view=None
                )
                return
            if locked(prepared.slip) != locked(view.slip):
                view.slip = prepared.slip
                note = "The odds changed since you looked: check them and confirm again."
                await interaction.edit_original_response(
                    content=None, embed=self.preview(view, prepared.age, note), view=view
                )
                return
            view.finish()
            parlays = self.bot.config.parlays
            try:
                placed = await store.place(
                    self.bot.db,
                    view.author_id,
                    prepared.slip,
                    max_open=parlays.max_open,
                    max_payout=parlays.max_payout,
                    at=now,
                )
            except BetError as exc:
                await interaction.edit_original_response(
                    content=f"Not placed: {exc}", embed=None, view=None
                )
                return
        record(
            self.bot,
            "parlay_placed",
            parlay_id=placed.id,
            user_id=placed.user_id,
            stake=placed.stake,
            odds_milli=placed.odds_milli,
            legs=len(placed.legs),
            public=view.public,
        )
        content = f"Placed: {placed.kind.lower()} #{placed.id}."
        if view.public:
            content += " " + await self.post_slip(placed, view.command.channel)
        await interaction.edit_original_response(
            content=content, embed=slip_embed(placed), view=None
        )

    async def post_slip(self, parlay: Parlay, channel: Any) -> str:
        """Post a public bet's slip in the channel (edited as it settles)."""
        unposted = "It couldn't be posted here, so only you see it."
        if channel is None:
            return unposted
        try:
            message = await channel.send(embed=slip_embed(parlay), allowed_mentions=NO_PINGS)
        except discord.HTTPException as exc:
            log.info("couldn't post the slip of bet %s: %r", parlay.id, exc)
            return unposted
        await store.set_message(self.bot.db, parlay.id, channel.id, message.id)
        return "Its slip is posted in this channel."

    def refresh_in_background(self) -> None:
        """An on-demand odds refresh (OddsService.fresh_quotes: its budget and
        pacing rules apply), one at a time, not awaited."""
        if self.background_refresh is not None and not self.background_refresh.done():
            return
        self.background_refresh = asyncio.create_task(self._refresh_odds())

    async def _refresh_odds(self) -> None:
        try:
            await self.odds.fresh_quotes()
        except Exception:
            log.exception("background odds refresh failed")

    # ---- member commands -------------------------------------------------

    @group.command(name="odds", description="Odds of the upcoming games")
    @per_member()
    @app_commands.autocomplete(team=team_autocomplete)
    @app_commands.describe(team="Only this team's game", public=PUBLIC)
    async def odds_command(
        self, interaction: discord.Interaction, team: str | None = None, public: bool = False
    ) -> None:
        await interaction.response.defer(ephemeral=not public, thinking=True)
        found = find_team(team) if team else None
        if team and found is None:
            await refuse(
                interaction, public, f"Unknown team {team!r}; use an abbreviation like CHI."
            )
            return
        now = datetime.now(UTC)
        board = await self.odds.fresh_quotes(now)
        offered = [o for o in offers.offers(board.quotes) if o.start <= now + ODDS_WINDOW]
        if found is not None:
            offered = [o for o in offered if found.abbrev in (o.away, o.home)]
        games: dict[int, list[Offer]] = {}
        for offer in sorted(offered, key=lambda o: (o.start, o.game_id)):
            games.setdefault(offer.game_id, []).append(offer)
        embed = discord.Embed(title="Odds", colour=COLOUR)
        shown = 0
        for picks in games.values():
            first = picks[0]
            books = ", ".join(sorted({o.bookmaker for o in picks}))
            name = f"{first.away} @ {first.home} · {offers.start_text(first.start)}"
            value = "\n".join([*offers.game_lines(picks), f"*{books}*"])[:EMBED_FIELD_MAX]
            # Discord: 25 fields, 6000 characters (room left for the notes)
            if shown == 25 or len(embed) + len(name) + len(value) > EMBED_BUDGET:
                break
            embed.add_field(name=name, value=value, inline=False)
            shown += 1
        notes = []
        if shown < len(games):
            notes.append(f"{len(games) - shown} more games: pick a `team`.")
        if not games:
            who = f"{found.abbrev}'s game" if found else "games"
            hours = int(ODDS_WINDOW.total_seconds() // 3600)
            notes.append(f"No odds for {who} in the next {hours} hours.")
        if board.problem:
            notes.append(board.problem)
        notes.append(
            f"Prices {age_text(board.age(now))} old. Bet with `/parlay place`: "
            "one leg is a single, more make a parlay."
        )
        if self.odds.props_offered():
            notes.append("Player props (goals, points, shots, saves...): `/parlay props`.")
        embed.description = "\n".join(notes)
        await answer(interaction, public, embed=embed)

    async def upcoming_games(self, now: datetime) -> list[NHLGame]:
        """The games not started that start within PROPS_WINDOW, soonest first."""
        games = await self.odds.nhl_games(now)
        return sorted(
            (g for g in games if now < g.start <= now + PROPS_WINDOW),
            key=lambda g: (g.start, g.game_id),
        )

    async def props_game(self, text: str, now: datetime) -> NHLGame | None:
        """The game `text` names: an autocomplete choice (its NHL id) or a
        team (its next game)."""
        games = await self.upcoming_games(now)
        if text.strip().isascii() and text.strip().isdigit():
            return next((g for g in games if g.game_id == int(text.strip())), None)
        team = find_team(text)
        if team is None:
            return None
        return next((g for g in games if team.abbrev in (g.away, g.home)), None)

    async def game_autocomplete(
        self, _interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """The games of the next PROPS_WINDOW whose teams match what is typed."""
        now = datetime.now(UTC)
        typed = current.lower().split()
        found = []
        for game in await self.upcoming_games(now):
            teams = [BY_ABBREV.get(game.away), BY_ABBREV.get(game.home)]
            hay = " ".join([game.away, game.home, *(t.name for t in teams if t)]).lower()
            if all(word in hay for word in typed):
                name = f"{game.away} @ {game.home} {offers.start_text(game.start)}"
                found.append(app_commands.Choice(name=name, value=str(game.game_id)))
        return found[:MAX_CHOICES]

    async def player_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """The players with cached props in the chosen game (no odds call)."""
        now = datetime.now(UTC)
        chosen = getattr(interaction.namespace, "game", None)
        game = await self.props_game(chosen, now) if isinstance(chosen, str) else None
        if game is None:
            return []
        names = sorted(
            {
                o.selection.player
                for o in offers.prop_offers(await self.odds.prop_quotes(now, game.game_id))
                if offers.player_matches(o, current[:100])
            }
        )
        return [app_commands.Choice(name=n[:100], value=n[:100]) for n in names[:MAX_CHOICES]]

    @group.command(name="props", description="A game's player props: goals, points, shots, saves")
    @per_member()
    @app_commands.autocomplete(game=game_autocomplete, player=player_autocomplete)
    @app_commands.describe(
        game="The game: start typing a team", player="Only this player's", public=PUBLIC
    )
    async def props_command(
        self,
        interaction: discord.Interaction,
        game: str,
        player: app_commands.Range[str, 1, 100] | None = None,
        public: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=not public, thinking=True)
        now = datetime.now(UTC)
        found = await self.props_game(game, now)
        if found is None:
            await refuse(interaction, public, PICK_GAME)
            return
        board = await self.odds.fresh_props(found, now)
        offered = offers.prop_offers(board.quotes)
        if player:
            offered = [o for o in offered if offers.player_matches(o, player)]
        title = f"Player props: {found.away} @ {found.home} · {offers.start_text(found.start)}"
        embed = discord.Embed(title=title, colour=COLOUR)
        notes = []
        fields = offers.prop_fields(offered)
        for name, value in fields:
            # Discord: 25 fields, 6000 characters (room left for the notes)
            if len(embed) + len(name) + len(value) > EMBED_BUDGET:
                notes.append("More markets than fit: pick a `player`.")
                break
            embed.add_field(name=name, value=value, inline=False)
        if board.problem:
            notes.append(board.problem)
        elif not fields:  # props, but none of this player's
            notes.append(f"No player props for {player or 'anyone'} in this game.")
        if fields:
            notes.append(
                f"Prices {age_text(board.age(now))} old. Bet with `/parlay place`: type the "
                "player's name in a leg. A game takes one leg: same-game bets move together."
            )
        embed.description = "\n".join(notes)
        await answer(interaction, public, embed=embed)

    @group.command(name="place", description="Bet points: one leg is a single, more make a parlay")
    @per_member()
    @app_commands.describe(
        stake="Points to bet (from your stocks cash)",
        leg1=LEG,
        leg2=LEG,
        leg3=LEG,
        leg4=LEG,
        leg5=LEG,
        leg6=LEG,
        leg7=LEG,
        leg8=LEG,
        leg9=LEG,
        leg10=LEG,
        public="Post the slip in the channel for everyone (default: only you)",
    )
    async def place(
        self,
        interaction: discord.Interaction,
        stake: app_commands.Range[int, 1, 10**12],
        leg1: str,
        leg2: str | None = None,
        leg3: str | None = None,
        leg4: str | None = None,
        leg5: str | None = None,
        leg6: str | None = None,
        leg7: str | None = None,
        leg8: str | None = None,
        leg9: str | None = None,
        leg10: str | None = None,
        public: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)  # the confirmation
        options = (leg1, leg2, leg3, leg4, leg5, leg6, leg7, leg8, leg9, leg10)
        keys = [key for key in options if key]
        user = interaction.user.id
        if (error := await onboarding_error(self.bot.db, user, "betting")) is not None:
            await interaction.followup.send(error, ephemeral=True)
            return
        prepared = await self.prepare(user, stake, keys, datetime.now(UTC))
        if prepared.slip is None:
            await interaction.followup.send(f"Not placed: {prepared.error}", ephemeral=True)
            return
        view = SlipConfirm(self, interaction, stake, keys, prepared.slip, public)
        await interaction.followup.send(
            embed=self.preview(view, prepared.age, None), view=view, ephemeral=True
        )

    @place.autocomplete("leg1")
    @place.autocomplete("leg2")
    @place.autocomplete("leg3")
    @place.autocomplete("leg4")
    @place.autocomplete("leg5")
    @place.autocomplete("leg6")
    @place.autocomplete("leg7")
    @place.autocomplete("leg8")
    @place.autocomplete("leg9")
    @place.autocomplete("leg10")
    async def leg_autocomplete(
        self, _interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Bets on the games not started, from the cached odds: an autocomplete
        must answer within 3 seconds, so stale odds (not offered) are refreshed
        in the background, for the next keystroke. Player props are those
        already fetched (/parlay props): typing never spends props credits."""
        now = datetime.now(UTC)
        if not await self.odds.is_fresh(now):
            self.refresh_in_background()
        offered = [
            *offers.offers(await self.odds.quotes(now)),
            *offers.prop_offers(await self.odds.prop_quotes(now)),
        ]
        found = offers.choices(offered, current[:100], MAX_CHOICES)
        return [app_commands.Choice(name=name, value=key) for name, key in found]

    @group.command(name="open", description="Your bets still open")
    @app_commands.describe(public=PUBLIC)
    async def open_command(self, interaction: discord.Interaction, public: bool = False) -> None:
        await interaction.response.defer(ephemeral=not public, thinking=True)
        bets = await store.open_for(self.bot.db, interaction.user.id)
        whose = f"{interaction.user.display_name}'s" if public else "Your"
        embed = bets_embed(
            f"{whose} open bets",
            bets,
            description="" if bets else "No open bets: `/parlay odds`, then `/parlay place`.",
        )
        await answer(interaction, public, embed=embed)

    @group.command(name="history", description="Your settled bets, newest first, and your record")
    @app_commands.describe(page="Page (10 bets a page, 1 = the newest)", public=PUBLIC)
    async def history_command(
        self,
        interaction: discord.Interaction,
        page: app_commands.Range[int, 1, 10_000] = 1,
        public: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=not public, thinking=True)
        db, user = self.bot.db, interaction.user.id
        bets = await store.history(db, user, page - 1)
        summary = record_text(await store.stats(db, user))
        if not bets:
            summary += "\nNo settled bets" + (" on this page." if page > 1 else " yet.")
        footer = f"Page {page}"
        if len(bets) == store.HISTORY_PAGE:
            footer += f" · older: /parlay history page:{page + 1}"
        whose = f"{interaction.user.display_name}'s" if public else "Your"
        embed = bets_embed(f"{whose} betting history", bets, description=summary, footer=footer)
        await answer(interaction, public, embed=embed)

    @group.command(name="leaderboard", description="Top bettors by profit")
    async def leaderboard(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)  # public: the board is for everyone
        try:
            board = await store.leaderboard(self.bot.db)
        except Exception:
            log.exception("/parlay leaderboard failed")
            await refuse(interaction, True, "Couldn't read the leaderboard; try again.")
            return
        lines = [f"{i}. <@{user}> · **{profit:+d}**" for i, (user, profit) in enumerate(board, 1)]
        embed = discord.Embed(
            title="Betting leaderboard (profit from settled bets)",
            description="\n".join(lines) or "No settled bets yet.",
            colour=COLOUR,
        )
        await answer(interaction, True, embed=embed)

    @app_commands.command(name="balance", description="Your points: cash, shares, open bets")
    @app_commands.describe(public=PUBLIC)
    @app_commands.guild_only()
    async def balance(self, interaction: discord.Interaction, public: bool = False) -> None:
        await interaction.response.defer(ephemeral=not public, thinking=True)
        db, user = self.bot.db, interaction.user.id
        if (error := await onboarding_error(db, user, "playing")) is not None:
            await refuse(interaction, public, error)
            return
        game = self.bot.get_cog("Stocks")
        try:
            if isinstance(game, Stocks):
                price = await game.current_prices()
            else:
                price = await stocks.latest_prices(db)
        except httpx.HTTPError:
            await refuse(interaction, public, NHL_DOWN)
            return
        account = await stocks.account(db, user)
        bets = await store.open_for(db, user)
        shares = sum(n * price.get(team, 1) for team, n in account.holdings.items())
        whose = f"{interaction.user.display_name}'s" if public else "Your"
        embed = discord.Embed(title=f"{whose} balance", colour=COLOUR)
        embed.add_field(name="Cash", value=f"{account.cash} points")
        embed.add_field(name="Shares", value=f"{shares} points at current prices")
        embed.add_field(
            name="Open bets",
            value=(
                f"{len(bets)} open, {account.open_stakes} staked, "
                f"paying up to {sum(b.potential_payout for b in bets)}"
            ),
        )
        embed.add_field(name="Net worth", value=f"**{account.worth(price)}** points", inline=False)
        embed.set_footer(
            text="One wallet for the stocks game and bets; open bets count at their stake."
        )
        await answer(interaction, public, embed=embed)

    # ---- moderator commands ----------------------------------------------

    @group.command(
        name="void", description="Void a bet or one leg: refund or leg dropped (moderators)"
    )
    @app_commands.rename(bet="id")
    @app_commands.describe(
        bet="The bet's number (#)",
        reason="Why (the owner sees it)",
        leg="Only this leg (1, 2, ...)",
    )
    @moderator_only()
    async def void(
        self,
        interaction: discord.Interaction,
        bet: app_commands.Range[int, 1],
        reason: app_commands.Range[str, 1, 200],
        leg: app_commands.Range[int, 1, MAX_LEGS] | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = datetime.now(UTC)
        async with self.settle_lock:
            # a bet its graded legs already decide settles the usual way first
            # (journal, slip, DM); the void then comes too late
            await self.settle(bet, now)
            try:
                after = await store.void(self.bot.db, bet, reason, leg_no=leg, at=now)
            except BetError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
        what = f"leg {leg} of " if leg is not None else ""
        line = (
            f"🚫 {interaction.user.mention} voided {what}<@{after.user_id}>'s "
            f"{after.kind.lower()} #{after.id}: {reason} ({result_text(after)}) (/parlay void)"
        )
        record(
            self.bot,
            "parlay_void",
            line,
            parlay_id=after.id,
            leg_no=leg,
            user_id=after.user_id,
            moderator_id=interaction.user.id,
            reason=reason,
            status=after.status,
            payout=after.payout,
        )
        if after.message:
            await self.edit_slip(after)
        elif self.bot.config.parlays.dm_results:
            await self.dm(after, voided_text(after, leg, reason))
        await interaction.followup.send(f"Done. {result_text(after)}.", ephemeral=True)

    @group.command(name="status", description="The odds source, its calls and credits (moderators)")
    @moderator_only()
    async def status(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = datetime.now(UTC)
        lines = status_lines(await self.odds.status(now), now)
        embed = discord.Embed(title="Odds status", description="\n".join(lines), colour=COLOUR)
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: Vezina) -> None:
    if bot.config.parlays.enabled:  # off: no commands, loops or odds calls (vezina-cdq)
        await bot.add_cog(Parlays(bot))
