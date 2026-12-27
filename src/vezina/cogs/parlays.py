"""Parlays and straight bets: the commands, odds refreshes and settlement
(epic vezina-dp1).

Loaded only with [parlays] enabled (vezina-cdq): off, there are no /parlay or
/balance commands, no loops and no odds cache (bot.odds_db is None); open
bets wait in the database and the first sweep once it is back on settles them
(or voids them, past void_after_hours).

- Commands (vezina-dp1.7): /parlay odds | bet | props | open | history |
  leaderboard, /balance, and the moderators' /parlay void | status. Member
  commands answer only the caller unless `public` (posted in the channel,
  mentioning no one; a refusal stays private); /parlay leaderboard is always
  public. Placing and the wallet need a finished onboarding
  (cogs.stocks.onboarding_error).
- /parlay bet (vezina-90e), the one way to place a bet (vezina-qfr), opens
  BetPanel, an ephemeral bet slip filled from menus (vezina.parlays.slip);
  its Place opens StakeModal (the stake, and who sees the bet) and the
  submit places at once, or shows the re-priced slip when a price moved, or
  takes off a leg whose game started or whose line moved (nothing placed;
  Place again).
- Same game parlays (vezina-nna): the panel's first menu (with player bets
  offered) picks a parlay or a same game parlay, whose legs are all on one
  game. Placing prices one with [parlays] same_game_factor
  (`same_game_factor`), and the bet keeps that factor.
- The placing path: `attempt` (the per-member `placing` cooldown;
  onboarding), `prepare` (prices from the odds of the moment, refreshed
  when stale and allowed; every rule: vezina.parlays.rules slip_error) and
  `commit` (store.place, the journal, a public bet's slip in the channel).
  Exile needs no check here: Vezina.guard_interactions refuses an exiled
  member's every interaction, buttons, menus and forms included.
- Player props (vezina-bra): /parlay props shows one game's (fetched on
  request from The Odds API, within its budget: OddsService.fresh_props);
  the panel's Player bets fetch a game's the same way, and placing a prop
  leg prices it again from them (refreshed when stale). A prop is graded
  from the NHL's boxscore once the game is official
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
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from vezina.cogs.stocks import onboarding_error
from vezina.config import MAX_LEGS
from vezina.modlog import record
from vezina.nhl.models import FINAL_STATES, ScheduledGame
from vezina.nhl.teams import find_team
from vezina.odds.providers import NHLGame
from vezina.odds.service import PROPS_UNAVAILABLE, OddsService, status_lines
from vezina.parlays import offers, settlement, store
from vezina.parlays.offers import Offer
from vezina.parlays.rules import (
    VOID,
    GameStats,
    Limits,
    Selection,
    Slip,
    factor_milli,
    has_started,
    slip_error,
)
from vezina.parlays.settlement import GameResult
from vezina.parlays.slip import ADDING, SLIP, BetSlip, locked, parse_stake
from vezina.parlays.store import BetError, Parlay
from vezina.parlays.view import (
    add_fields,
    age_text,
    bet_slip_embed,
    bets_embed,
    record_text,
    result_text,
    settled_text,
    slip_embed,
    voided_text,
)
from vezina.permissions import moderator_only
from vezina.services.choices import CHOICE_NAME_MAX, MAX_CHOICES, team_autocomplete
from vezina.services.cogs import loaded_cog
from vezina.services.cooldowns import COOLDOWN_SECONDS, Cooldown, per_member, wait_text
from vezina.services.loops import survive
from vezina.services.refs import parse_ref
from vezina.services.replies import answer, refuse, reply
from vezina.services.text import EMBED_FIELD_MAX, NO_PINGS
from vezina.stocks import market
from vezina.stocks import store as stocks

if TYPE_CHECKING:
    from vezina.bot import Vezina
    from vezina.cogs.stocks import Stocks

log = logging.getLogger(__name__)
ODDS_MINUTES = 5
SWEEP_MINUTES = 5
ODDS_WINDOW = timedelta(hours=36)  # /parlay odds shows the games starting this soon
COLOUR = discord.Colour.blurple()
NHL_DOWN = "Couldn't reach the NHL right now; try again in a minute."
PUBLIC = "Post it in the channel for everyone (default: only you)"
PROPS_WINDOW = timedelta(hours=36)  # /parlay props lists the games starting this soon
PICK_GAME = "Pick a game from the list (type a team)."
NOT_PLACED = "Not placed:"
# why placing found a leg gone for good (Prepared.gone): the panel takes it off
GONE_OFF_OFFER = (
    "it isn't on offer any more (its game started, its line moved or its odds are "
    "too old); pick it again."
)
GONE_STARTED = "its game has started (bets close at puck drop)."
# the /parlay bet panel (BetPanel): an ephemeral message is edited through an
# interaction token, which lasts 15 minutes
PANEL_LIFE = timedelta(minutes=14)
# the Place form outlives its panel this long: a late sending is still answered
FORM_GRACE = timedelta(minutes=1)
PANEL_EXPIRED = (
    f"This bet slip closed after {int(PANEL_LIFE.total_seconds() // 60)} minutes: nothing "
    "was placed. `/parlay bet` opens a new one."
)
PANEL_CLOSED = "This bet slip is closed: `/parlay bet` opens a new one."
PANEL_NOT_YOURS = "This bet slip isn't yours: `/parlay bet` opens your own."
PANEL_FAILED = (
    "Something went wrong with your bet slip; it has been logged. `/parlay open` lists your bets."
)
PANEL_EMPTY = "Add a leg first."
NOTHING_TO_BET = "Nothing to bet on: no game ahead has odds right now."
ODDS_MOVED = "Not placed: the odds changed since you looked. Check them and place again."
SLIP_CHANGED = "Not placed: your slip changed since you opened the form. Check it and place again."
NOTHING_PLACED = "Nothing was placed."
BAD_STAKE = "Type your stake as a whole number of points, like 25."
STAKE_TEXT_MAX = 20  # the stake field's length: "1,000,000,000,000" fits
PUBLIC_BET = "public"  # the stake form's audience menu values
PRIVATE_BET = "private"


class ResultUnavailable(Exception):
    """The NHL's result of a game can't be read right now."""


@dataclass(frozen=True)
class Prepared:
    """A slip priced from the odds of the moment, or why it can't be placed
    (member-facing, as shown) and, among its legs, those gone for good: {leg
    index: why} (off the offer, or their game started)."""

    slip: Slip | None
    error: str | None
    age: timedelta | None  # how old the prices are
    gone: dict[int, str] = field(default_factory=dict)
    broke_rule: bool = False  # refused by a rule (slip_error): fixable on the slip at once


class PanelSelect(discord.ui.Select["BetPanel"]):
    """The bet slip panel's menu of the moment (BetSlip.options)."""

    def __init__(self, panel: BetPanel) -> None:
        state = panel.state
        choices = [
            discord.SelectOption(label=o.label, value=o.value, description=o.description)
            for o in state.options()
        ]
        super().__init__(placeholder=state.placeholder(), options=choices)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.panel.choose(interaction, self.values[0])


class PanelButton(discord.ui.Button["BetPanel"]):
    """A bet slip panel button: a click runs `action`."""

    def __init__(
        self,
        label: str,
        action: Callable[[discord.Interaction], Awaitable[None]],
        *,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label, style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.action(interaction)


class StakeModal(discord.ui.Modal):
    """The bet slip panel's Place form: the stake (the last one entered,
    prefilled) and who sees the bet, a menu. Sending it places the bet
    (BetPanel.submit) if the slip is still the one it was opened on (`shown`);
    it lasts as long as the panel, and FORM_GRACE more to say the slip
    closed."""

    def __init__(self, panel: BetPanel, cash: int) -> None:
        state = panel.state
        title = f"Place your {state.kind().lower()}"
        lasts = panel.closes + FORM_GRACE - datetime.now(UTC)
        super().__init__(title=title, timeout=max(lasts.total_seconds(), 1.0))
        self.panel = panel
        self.shown = locked(state.legs)  # the slip the member agrees to place
        self.stake: discord.ui.TextInput[StakeModal] = discord.ui.TextInput(
            placeholder="Points, like 25",
            default=None if state.stake is None else str(state.stake),
            max_length=STAKE_TEXT_MAX,
        )
        everyone = discord.SelectOption(
            label="Everyone in this channel",
            value=PUBLIC_BET,
            description="Your slip is posted here, mentioning no one",
            default=state.public,
        )
        only_me = discord.SelectOption(label="Only me", value=PRIVATE_BET, default=not state.public)
        self.audience: discord.ui.Select[StakeModal] = discord.ui.Select(
            options=[only_me, everyone]
        )
        hint = state.stake_hint(cash, panel.cog.bot.config.parlays.max_stake)
        stake = discord.ui.Label(text="Stake (points)", description=hint, component=self.stake)
        self.add_item(stake)
        self.add_item(discord.ui.Label(text="Who sees the bet", component=self.audience))

    async def on_submit(self, interaction: discord.Interaction, /) -> None:
        public = PUBLIC_BET in self.audience.values
        await self.panel.submit(interaction, self.stake.value, public, self.shown)

    async def on_error(self, interaction: discord.Interaction, error: Exception, /) -> None:
        await self.panel.failed(interaction, error)


class BetPanel(discord.ui.View):
    """/parlay bet's bet slip panel, an ephemeral message: the slip
    (vezina.parlays.slip BetSlip, drawn by vezina.parlays.view
    bet_slip_embed) and its buttons, Add leg / Remove leg / Clear / Place, or
    the menu of the moment with a way back. Place opens StakeModal, whose
    sending places the bet through the cog's shared placing path.

    The invoking member's only, for PANEL_LIFE from the command however busy
    (`timeout` counts down to `closes`), then disabled through the command's
    own interaction token, which lasts 15 minutes: that edit always works.
    Transient on purpose, unlike the persistent DynamicItem buttons: an
    ephemeral message can't be edited without a live token, and a restart
    forgets the slip (nothing was placed). A click is answered at once (a
    defer: it may call the odds source), then handled under `lock`, one at a
    time."""

    def __init__(self, cog: Parlays, command: discord.Interaction, state: BetSlip) -> None:
        self.closes = command.created_at + PANEL_LIFE  # before View reads `timeout`
        super().__init__()
        self.cog = cog
        self.command = command  # the /parlay bet interaction: its message is the panel
        self.owner_id = command.user.id
        self.state = state
        self.lock = asyncio.Lock()
        self.finished = False  # placed or closed
        self.redraw()

    @property
    def timeout(self) -> float | None:
        """The seconds left until `closes`: discord.py restarts its timer from
        this at every click and redraw, so the panel closes at `closes`."""
        return max((self.closes - datetime.now(UTC)).total_seconds(), 0.001)

    @timeout.setter
    def timeout(self, value: float | None) -> None:
        """Ignored (View's own default included): the panel closes at `closes`."""

    def embed(self, now: datetime) -> discord.Embed:
        max_payout = self.cog.bot.config.parlays.max_payout
        return bet_slip_embed(self.state, max_payout=max_payout, now=now, closes=self.closes)

    def redraw(self) -> None:
        """The components of the slip's state: its buttons, or a menu."""
        self.clear_items()
        state = self.state
        if state.mode == SLIP:
            empty, full = not state.legs, len(state.legs) >= state.max_legs
            primary, success = discord.ButtonStyle.primary, discord.ButtonStyle.success
            self.add_item(PanelButton("Add leg", self.show_games, style=primary, disabled=full))
            self.add_item(PanelButton("Remove leg", self.show_legs, disabled=empty))
            self.add_item(PanelButton("Clear", self.clear_slip, disabled=empty))
            self.add_item(PanelButton("Place", self.open_stake_form, style=success, disabled=empty))
            return
        self.add_item(PanelSelect(self))
        if state.mode == ADDING and not state.at_first_menu():
            self.add_item(PanelButton("Back", self.go_back))
        self.add_item(PanelButton("Back to slip", self.show_slip))

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(PANEL_NOT_YOURS, ephemeral=True)
        return False

    async def update(
        self, interaction: discord.Interaction, change: Callable[[datetime], Any]
    ) -> None:
        """Answer a click at once, then (under the lock) take the games that
        started off the slip, apply `change` (it may be awaitable) and redraw."""
        await interaction.response.defer()
        async with self.lock:
            if self.finished:
                return
            now = datetime.now(UTC)
            self.state.notes.clear()
            self.state.prune(now)
            await discord.utils.maybe_coroutine(change, now)
            await self.show(interaction, now)

    async def show(self, interaction: discord.Interaction, now: datetime) -> None:
        self.state.tidy()
        self.redraw()
        await interaction.edit_original_response(content=None, embed=self.embed(now), view=self)

    async def choose(self, interaction: discord.Interaction, value: str) -> None:
        await self.update(interaction, lambda now: self.pick(value, now))

    async def pick(self, value: str, now: datetime) -> None:
        """A menu pick; Player bets fetch the game's props first."""
        if self.state.choose(value) and (game_id := self.state.needs_props()) is not None:
            found, teams, problem = await self.cog.game_props(game_id, now)
            self.state.load_props(game_id, found, teams, problem)

    async def show_games(self, interaction: discord.Interaction) -> None:
        await self.update(interaction, self.reload_games)

    async def reload_games(self, now: datetime) -> None:
        """Add leg: the menus' odds as of now, then the game menu."""
        offered, problem = await self.cog.panel_offers(now)
        self.state.offered = offered
        self.state.prune(now)
        if problem:
            self.state.note(problem)
        self.state.start_adding()

    async def show_legs(self, interaction: discord.Interaction) -> None:
        await self.update(interaction, lambda _now: self.state.start_removing())

    async def clear_slip(self, interaction: discord.Interaction) -> None:
        await self.update(interaction, lambda _now: self.state.clear())

    async def go_back(self, interaction: discord.Interaction) -> None:
        await self.update(interaction, lambda _now: self.state.back())

    async def show_slip(self, interaction: discord.Interaction) -> None:
        await self.update(interaction, lambda _now: self.state.to_slip())

    async def open_stake_form(self, interaction: discord.Interaction) -> None:
        """Place: the stake form, the click's answer (a modal can't follow a defer)."""
        if self.finished or not self.state.legs:
            text = PANEL_CLOSED if self.finished else PANEL_EMPTY
            await interaction.response.send_message(text, ephemeral=True)
            return
        account = await stocks.account(self.cog.bot.db, self.owner_id)
        await interaction.response.send_modal(StakeModal(self, account.cash))

    async def submit(
        self,
        interaction: discord.Interaction,
        stake_text: str,
        public: bool,
        shown: tuple[tuple[int, Selection, int], ...],
    ) -> None:
        """The stake form sent (opened on the slip `shown`, slip.locked):
        place the slip through the cog's placing path (`attempt`, then
        `commit`), the panel becoming its receipt. Else nothing is placed and the panel says why and
        stays: a slip changed since the form opened (another sending re-priced
        it) is shown, a moved price shows the slip re-priced, a leg whose game
        started or that left the offer comes off; those, and a stake or slip
        the rules refuse, give the placing cooldown back, since placing again
        at once is the member's fix or confirmation."""
        await interaction.response.defer()
        async with self.lock:
            if self.finished:
                await interaction.followup.send(PANEL_CLOSED, ephemeral=True)
                return
            now = datetime.now(UTC)
            state = self.state
            state.notes.clear()
            state.public = public
            placed = await self.place_slip(stake_text, public, shown, now)
            if placed is None:
                await self.show(interaction, now)
                return
            parlay, content = placed
            self.stop()
            await interaction.edit_original_response(
                content=content, embed=slip_embed(parlay), view=None
            )

    async def place_slip(
        self,
        stake_text: str,
        public: bool,
        shown: tuple[tuple[int, Selection, int], ...],
        now: datetime,
    ) -> tuple[Parlay, str] | None:
        """`submit`'s placing: (the bet, its receipt line), the panel then
        `finished`, or None with the panel's notes saying why nothing was
        placed."""
        state = self.state
        stake = parse_stake(stake_text)
        if stake is None:
            state.note(BAD_STAKE)
            return None
        state.stake = stake
        legs = len(state.legs)
        state.prune(now)
        if len(state.legs) < legs:  # a game started meanwhile: check the slip
            state.notes.insert(0, NOTHING_PLACED)
            return None
        if not state.legs:
            state.note(PANEL_EMPTY)
            return None
        if locked(state.legs) != shown:  # changed behind the form: not what was agreed
            same_picks = [(game_id, selection) for game_id, selection, _ in shown]
            state.note(ODDS_MOVED if same_picks == state.picks() else SLIP_CHANGED)
            return None
        same_game = state.same_game_id() is not None
        prepared = await self.cog.attempt(
            self.owner_id, stake, state.picks(), now, same_game=same_game
        )
        if prepared.gone:
            self.cog.placing.forget(self.owner_id)
            state.note(NOTHING_PLACED)
            state.drop(prepared.gone)
            return None
        if prepared.slip is None:
            if prepared.broke_rule:
                self.cog.placing.forget(self.owner_id)
            state.note(prepared.error or NOT_PLACED)
            return None
        if locked(prepared.slip.legs) != locked(state.legs):
            self.cog.placing.forget(self.owner_id)
            state.reprice(prepared.slip)
            state.note(ODDS_MOVED)
            return None
        channel = self.command.channel
        # finished before storing: whatever fails once the bet is stored, the
        # panel can't place it a second time
        self.finished = True
        placed, content = await self.cog.commit(self.owner_id, prepared.slip, public, channel, now)
        if placed is None:  # store.place refused it (BetError), a rule: nothing stored
            self.finished = False
            self.cog.placing.forget(self.owner_id)
            state.note(content)
            return None
        return placed, content

    async def on_timeout(self) -> None:
        """Closed: disabled, through the command's own token (PANEL_LIFE)."""
        async with self.lock:
            if self.finished:
                return
            self.finished = True
            self.state.notes.clear()
            for item in self.children:
                if isinstance(item, discord.ui.Button | discord.ui.Select):
                    item.disabled = True
            with contextlib.suppress(discord.HTTPException):
                await self.command.edit_original_response(
                    content=PANEL_EXPIRED, embed=self.embed(datetime.now(UTC)), view=self
                )

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any], /
    ) -> None:
        await self.failed(interaction, error)

    async def failed(self, interaction: discord.Interaction, error: Exception) -> None:
        """A click or the stake form failed: logged and the member told, never raised."""
        log.error("the bet slip panel of %s failed", self.owner_id, exc_info=error)
        with contextlib.suppress(discord.HTTPException):
            await reply(interaction, PANEL_FAILED)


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
        # a placing attempt per member every 15 s, from any of their panels
        self.placing = Cooldown(timedelta(seconds=COOLDOWN_SECONDS))

    async def cog_load(self) -> None:
        self.odds_loop.start()
        self.settle_loop.start()

    async def cog_unload(self) -> None:
        self.odds_loop.cancel()
        self.settle_loop.cancel()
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
            await self.dm(parlay, settled_text(parlay))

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

    def same_game_factor(self) -> int:
        """[parlays] same_game_factor in thousandths: what a same game parlay
        placed now is priced with (and keeps)."""
        return factor_milli(self.bot.config.parlays.same_game_factor)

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

    async def attempt(
        self,
        user_id: int,
        stake: int,
        picks: Sequence[tuple[int, Selection]],
        now: datetime,
        *,
        same_game: bool,
    ) -> Prepared:
        """Start placing the /parlay bet panel's slip: charge the member's
        `placing` cooldown (a member on it is told how long to wait), check
        onboarding, then `prepare` the slip."""
        if (wait := self.placing.wait(user_id, now)) is not None:
            return Prepared(None, wait_text(wait.total_seconds()), None)
        if (error := await onboarding_error(self.bot.db, user_id, "betting")) is not None:
            return Prepared(None, error, None)
        return await self.prepare(user_id, stake, picks, now, same_game=same_game)

    async def prepare(
        self,
        user_id: int,
        stake: int,
        picks: Sequence[tuple[int, Selection]],
        now: datetime,
        *,
        same_game: bool,
    ) -> Prepared:
        """Price the picked legs from the odds of the moment (refreshed first
        when stale and allowed) and check the slip against every rule.
        `same_game`: the legs make a same game parlay, priced with today's
        factor (one leg alone is a single)."""
        offered, problem, age = await self.offered_now(picks, now)
        why = f" {problem}" if problem else ""
        found = [offers.find(offered, game_id, selection) for game_id, selection in picks]
        chosen = [offer for offer in found if offer is not None]
        if len(chosen) < len(found):
            missing = [n for n, offer in enumerate(found) if offer is None]
            # with a problem (odds too old and not refreshed) the legs may be
            # missing only for now: none is gone for good
            gone = {} if problem else dict.fromkeys(missing, GONE_OFF_OFFER)
            text = (
                f"{NOT_PLACED} Leg {missing[0] + 1} isn't on offer any more (its game started, "
                f"its line moved or its odds are too old); pick it again.{why}"
            )
            return Prepared(None, text, age, gone)
        try:
            games = await self.nhl_games(chosen)
        except httpx.HTTPError:
            return Prepared(None, f"{NOT_PLACED} {NHL_DOWN}", age)
        legs = tuple(
            o.leg(games[o.game_id].start_utc if o.game_id in games else o.start) for o in chosen
        )
        factor = self.same_game_factor() if same_game and len(legs) > 1 else None
        slip = Slip(legs, stake, factor)
        db = self.bot.db
        account = await stocks.account(db, user_id)  # opens it: placing needs it
        game_states = {game_id: g.state for game_id, g in games.items()}
        error = slip_error(
            slip,
            now=now,
            cash=account.cash,
            open_count=len(await store.open_for(db, user_id)),
            game_states=game_states,
            limits=self.limits(),
        )
        if error is None:
            return Prepared(slip, None, age)
        started = {
            n: GONE_STARTED for n, leg in enumerate(legs) if has_started(leg, now, game_states)
        }
        return Prepared(None, f"{NOT_PLACED} {error}{why}", age, started, broke_rule=True)

    async def commit(
        self, user_id: int, slip: Slip, public: bool, channel: Any, now: datetime
    ) -> tuple[Parlay | None, str]:
        """Place a slip `prepare` priced: debit and record it (store.place
        checks again what another task could change: the cash, the open-bet
        limit), journal it and post a public bet's slip in `channel`. (The
        bet, its receipt line), or (None, why it wasn't placed)."""
        parlays = self.bot.config.parlays
        try:
            placed = await store.place(
                self.bot.db,
                user_id,
                slip,
                max_open=parlays.max_open,
                max_payout=parlays.max_payout,
                at=now,
            )
        except BetError as exc:
            return None, f"{NOT_PLACED} {exc}"
        record(
            self.bot,
            "parlay_placed",
            parlay_id=placed.id,
            user_id=placed.user_id,
            stake=placed.stake,
            odds_milli=placed.odds_milli,
            legs=len(placed.legs),
            same_game_factor_milli=placed.same_game_factor_milli,
            public=public,
        )
        content = f"Placed: {placed.kind.lower()} #{placed.id}."
        if public:
            content += " " + await self.post_slip(placed, channel)
        return placed, content

    async def post_slip(self, parlay: Parlay, channel: Any) -> str:
        """Post a public bet's slip in the channel (edited as it settles). The
        bet is placed already: a failure is logged and said, never raised."""
        unposted = "It couldn't be posted here, so only you see it."
        if channel is None:
            return unposted
        try:
            message = await channel.send(embed=slip_embed(parlay), allowed_mentions=NO_PINGS)
        except discord.HTTPException as exc:  # no access to the channel, say
            log.info("couldn't post the slip of bet %s: %r", parlay.id, exc)
            return unposted
        except Exception:
            log.exception("posting the slip of bet %s failed", parlay.id)
            return unposted
        try:
            await store.set_message(self.bot.db, parlay.id, channel.id, message.id)
        except Exception:
            log.exception("recording the posted slip of bet %s failed", parlay.id)
            return "Its slip is posted in this channel, but it won't show the result."
        return "Its slip is posted in this channel."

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
        fields = []
        for picks in games.values():
            first = picks[0]
            books = ", ".join(sorted({o.bookmaker for o in picks}))
            name = f"{first.away} @ {first.home} · {offers.start_text(first.start)}"
            value = "\n".join([*offers.game_lines(picks), f"*{books}*"])[:EMBED_FIELD_MAX]
            fields.append((name, value))
        embed = discord.Embed(title="Odds", colour=COLOUR)
        shown = add_fields(embed, fields)  # room left for the notes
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
            f"Prices {age_text(board.age(now))} old. Bet with `/parlay bet`: "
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
            hay = f"{game.away} {game.home} {offers.team_names(game.away, game.home)}".lower()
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
                if offers.player_matches(o, current[:CHOICE_NAME_MAX])
            }
        )
        shown = [n[:CHOICE_NAME_MAX] for n in names[:MAX_CHOICES]]
        return [app_commands.Choice(name=n, value=n) for n in shown]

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
        if add_fields(embed, fields) < len(fields):  # room left for the notes
            notes.append("More markets than fit: pick a `player`.")
        if board.problem:
            notes.append(board.problem)
        elif not fields:  # props, but none of this player's
            notes.append(f"No player props for {player or 'anyone'} in this game.")
        if fields:
            notes.append(
                f"Prices {age_text(board.age(now))} old. Bet in `/parlay bet`. A parlay takes "
                "one leg per game; a same game parlay combines one game's bets."
            )
        embed.description = "\n".join(notes)
        await answer(interaction, public, embed=embed)

    async def panel_offers(self, now: datetime) -> tuple[list[Offer], str | None]:
        """What the /parlay bet menus list: the games' odds (refreshed first
        when stale and allowed, as for /parlay odds) and the player props
        already fetched; and why the odds couldn't be refreshed, if so."""
        board = await self.odds.fresh_quotes(now)
        offered = offers.offers(board.quotes)
        if self.odds.props_offered():
            offered += offers.prop_offers(await self.odds.prop_quotes(now))
        return offered, board.problem

    async def game_props(
        self, game_id: int, now: datetime
    ) -> tuple[list[Offer], dict[int, str], str | None]:
        """A game's player props for the panel's Player bets, fetched as
        /parlay props fetches them (OddsService.fresh_props: its window, budget
        and pacing, and its member-facing reasons), with their players' teams
        from the NHL rosters: (props, {player id: team}, why there are none).
        A failure is logged, and the member told props are unavailable."""
        try:
            game = next((g for g in await self.odds.nhl_games(now) if g.game_id == game_id), None)
            if game is None:  # not an NHL game any more: nothing on offer
                return [], {}, None
            board = await self.odds.fresh_props(game, now)
            found = offers.prop_offers(board.quotes)
            if not found:
                return [], {}, board.problem
            players = await self.odds.game_players(game, now) or []
        except Exception:
            log.exception("player props of game %s for a bet slip failed", game_id)
            return [], {}, PROPS_UNAVAILABLE
        return found, {p.nhl_id: p.team for p in players}, None

    @group.command(
        name="bet", description="A bet slip to fill from menus: games, bets and odds, then place it"
    )
    @per_member()
    async def bet_command(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)  # the panel
        user = interaction.user.id
        if (error := await onboarding_error(self.bot.db, user, "betting")) is not None:
            await interaction.followup.send(error, ephemeral=True)
            return
        now = datetime.now(UTC)
        offered, problem = await self.panel_offers(now)
        parlays = self.bot.config.parlays
        state = BetSlip(
            parlays.max_legs,
            self.odds.props_offered(),
            offered,
            same_game_factor_milli=self.same_game_factor(),
        )
        state.start_adding()  # an empty slip opens on its parlay type (or game) menu
        state.tidy()
        if state.mode != ADDING:
            text = " ".join(filter(None, (NOTHING_TO_BET, problem)))
            await interaction.followup.send(text, ephemeral=True)
            return
        panel = BetPanel(self, interaction, state)
        await interaction.followup.send(embed=panel.embed(now), view=panel, ephemeral=True)

    @group.command(name="open", description="Your bets still open")
    @app_commands.describe(public=PUBLIC)
    async def open_command(self, interaction: discord.Interaction, public: bool = False) -> None:
        await interaction.response.defer(ephemeral=not public, thinking=True)
        bets = await store.open_for(self.bot.db, interaction.user.id)
        whose = f"{interaction.user.display_name}'s" if public else "Your"
        embed = bets_embed(
            f"{whose} open bets",
            bets,
            description="" if bets else "No open bets: `/parlay odds`, then `/parlay bet`.",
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
        game: Stocks | None = loaded_cog(self.bot, "Stocks")
        try:
            if game is not None:
                price = await game.current_prices()
            else:
                price = await stocks.latest_prices(db)
        except httpx.HTTPError:
            await refuse(interaction, public, NHL_DOWN)
            return
        account = await stocks.account(db, user)
        bets = await store.open_for(db, user)
        shares = market.holdings_value(account.holdings, price)
        whose = f"{interaction.user.display_name}'s" if public else "Your"
        embed = discord.Embed(title=f"{whose} balance", colour=COLOUR)
        embed.add_field(name="Cash", value=f"{account.cash} points")
        embed.add_field(name="Shares", value=f"{shares} points at current prices")
        embed.add_field(
            name="Open bets",
            value=(
                f"{len(bets)} open, {account.open_stakes} staked, "
                f"paying up to {sum(b.payout_if_won for b in bets)}"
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
