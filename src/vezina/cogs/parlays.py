"""Bets on NHL games (game and player bets, parlays): the commands, odds refreshes and settlement
(epic vezina-dp1).

Loaded only with [parlays] enabled (vezina-cdq): off, there are no betting
commands (/bet, /bets, /odds, /props, /bet-history, /bet-void, /bet-status)
or /balance, no loops and no odds cache (bot.odds_db is None); open
bets wait in the database and the first sweep once it is back on settles them
(or voids them, past void_after_hours).

- Commands (vezina-dp1.7, named so by vezina-l09): /odds, /bet, /props,
  /bets (open bets), /bet-history, /balance, and the moderators' /bet-void
  and /bet-status. Member commands answer only the caller unless `public`
  (posted in the channel, mentioning no one; a refusal stays private).
  Placing and the wallet need a finished onboarding
  (vezina.onboarding.store onboarding_error). The leaderboard, net worth with betting
  profit, is the stocks cog's /leaderboard.
- /bet (vezina-90e), the one way to place a bet (vezina-qfr), opens
  BetPanel, an ephemeral bet slip filled from menus (vezina.parlays.slip);
  its Place opens StakeModal (the stake, and who sees the bet) and the
  submit places at once, or shows the re-priced slip when a price moved, or
  takes off a leg whose game started or whose line moved (nothing placed;
  Place again).
- The slip's kind follows from its legs (vezina-l09): one leg is a game or
  player bet; from there Add leg's bet type is Add another game (a parlay,
  one leg per game) or Add player bet, on the same game (a same game parlay,
  vezina-nna; vezina-8qh).
  Placing prices a same game parlay with [parlays] same_game_factor, and
  the bet keeps that factor. Those rules on the legs alone are
  vezina.parlays.tree's, shared with the bet page.
- The placing path is vezina.parlays.placing's Betting (`betting`), shared
  with the bet page (vezina-ojs): the per-member `placing` cooldown (from
  any panel or page), onboarding, prices from the odds of the moment
  (refreshed when stale and allowed; every rule: vezina.parlays.rules
  slip_error), store.place, the journal, and a public bet's slip posted in
  #the-books (`books_poster`), from either front end.
  Exile needs no check here: Vezina.guard_interactions refuses an exiled
  member's every interaction, buttons, menus and forms included.
- Player props (vezina-bra): /props shows one game's (fetched on
  request from The Odds API, within its budget: OddsService.fresh_props);
  the panel's Player bets fetch a game's the same way, and placing a prop
  leg prices it again from them (refreshed when stale). A prop is graded
  from the NHL's boxscore once the game is official
  (vezina.parlays.settlement.props_ready), fetched only then.
- Bet links (vezina-ojs.2, vezina.web.links): with [web] enabled and the page
  served (`bet_links_on`), /bet's panel carries an OPEN_IN_BROWSER link
  button to a link of its own, and the receipt of a bet placed from it a
  button to the bet's link (`receipt_link`): ephemeral only, never on a
  public slip, in the journal or in a log. The link's draft is the panel's
  slip, shared with the page (vezina-ojs.8): the panel saves it with every
  change, reads it again at every click (and with its REFRESH button), and
  shows the bet once the page placed it (BetPanel.sync).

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
  result, and once it settles gets a reply saying how it went
  (`post_outcome`, vezina-b4q: once per bet, parlay_outcome_posts); a private
  bet's owner gets a DM when it settles ([parlays] dm_results). Discord
  failures are logged, never raised. Payouts and
  automatic voids are journaled (vezina.modlog.record, no #mod-log line).
- The daily Three Stars (vezina-6bg, vezina.parlays.stars): after each sweep,
  `post_three_stars` posts yesterday's biggest winners in #the-books once
  they are due, mentioning no one; three_stars_days keeps the days done, so
  a restart never posts one again.
- [bot] debug (vezina-vx5): `self.odds` is vezina.parlays.example's
  ExampleOdds, so the example games are on offer everywhere; their legs are
  never graded from the NHL (settle_game skips their ids, debug or not), only
  by /debug settle-example (cogs.debug, through `grade_legs`).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import chain
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.config import MAX_LEGS
from vezina.modlog import record
from vezina.nhl.models import FINAL_STATES
from vezina.nhl.teams import find_team
from vezina.odds.providers import NHLGame
from vezina.odds.service import OddsService, status_lines
from vezina.onboarding.store import onboarding_error
from vezina.parlays import example, offers, settlement, stars, store
from vezina.parlays.draft import Draft
from vezina.parlays.example import ExampleOdds
from vezina.parlays.offers import Offer
from vezina.parlays.placing import ODDS_MOVED, Betting, SlipPoster
from vezina.parlays.rules import VOID, GameStats, Selection
from vezina.parlays.settlement import GameResult, Verdict
from vezina.parlays.slip import ADDING, SLIP, BetSlip, parse_stake
from vezina.parlays.store import BetError, Parlay, PlacedLeg
from vezina.parlays.tree import GONE_OFF_OFFER, locked
from vezina.parlays.view import (
    add_fields,
    age_text,
    bet_slip_embed,
    bets_embed,
    outcome_text,
    record_text,
    result_text,
    settled_text,
    slip_embed,
    voided_text,
)
from vezina.permissions import MODERATOR, moderator_only
from vezina.services.choices import CHOICE_NAME_MAX, MAX_CHOICES, team_autocomplete
from vezina.services.cogs import loaded_cog
from vezina.services.cooldowns import COOLDOWN_SECONDS, Cooldown, per_member
from vezina.services.guild import live_text_channel, main_guild
from vezina.services.loops import survive
from vezina.services.refs import format_ref, parse_ref
from vezina.services.replies import answer, refuse, reply
from vezina.services.text import EMBED_FIELD_MAX, NHL_DOWN, NO_PINGS
from vezina.stocks import chart, market, worth
from vezina.stocks import store as stocks
from vezina.web import links

if TYPE_CHECKING:
    from vezina.bot import Vezina
    from vezina.cogs.stocks import Stocks
    from vezina.cogs.web import Web

log = logging.getLogger(__name__)
ODDS_MINUTES = 5
SWEEP_MINUTES = 5
# a public bet's outcome post: sent as it settles, then tried again by each
# sweep after a failed send, this many sends in all (about an hour)
OUTCOME_TRIES = 12
ODDS_WINDOW = timedelta(hours=36)  # /odds shows the games starting this soon
COLOUR = discord.Colour.blurple()
BALANCE_CHART = "balance.png"  # /balance's net worth chart attachment
BALANCE_RGB = (241, 196, 15)  # the chart's line: moneybag gold
BALANCE_NAME_MAX = 24  # characters of the member's name on the chart
PUBLIC = "Post it in the channel for everyone (default: only you)"
PROPS_WINDOW = timedelta(hours=36)  # /props lists the games starting this soon
PICK_GAME = "Pick a game from the list (type a team)."
# the /bet panel (BetPanel): an ephemeral message is edited through an
# interaction token, which lasts 15 minutes
PANEL_LIFE = timedelta(minutes=14)
# the Place form outlives its panel this long: a late sending is still answered
FORM_GRACE = timedelta(minutes=1)
PANEL_EXPIRED = (
    f"This bet slip closed after {int(PANEL_LIFE.total_seconds() // 60)} minutes: nothing "
    "was placed. `/bet` opens a new one."
)
PANEL_CLOSED = "This bet slip is closed: `/bet` opens a new one."
PANEL_NOT_YOURS = "This bet slip isn't yours: `/bet` opens your own."
PANEL_FAILED = (
    "Something went wrong with your bet slip; it has been logged. `/bets` lists your bets."
)
PANEL_EMPTY = "Add a leg first."
NOTHING_TO_BET = "Nothing to bet on: no game ahead has odds right now."
SLIP_CHANGED = "Not placed: your slip changed since you opened the form. Check it and place again."
NOTHING_PLACED = "Nothing was placed."
BAD_STAKE = "Type your stake as a whole number of points, like 25."
STAKE_TEXT_MAX = 20  # the stake field's length: "1,000,000,000,000" fits
PUBLIC_BET = "public"  # the stake form's audience menu values
PRIVATE_BET = "private"
# the public choice: the slip goes to #the-books, as on the bet page (vezina-8qh)
POST_TO_BOOKS = f"Post to #{names.THE_BOOKS}"
# the bet links' buttons (vezina.web.links), on the panel and on its receipt
OPEN_IN_BROWSER = "Open in browser"
BET_IN_BROWSER = "See it in your browser"
# a panel with a bet link: its slip as the page left it (BetPanel.sync)
REFRESH = "Refresh"
CHANGED_IN_BROWSER = "Your slip changed in the browser; here it is."
PLACED_IN_BROWSER = "Placed in your browser: {kind} #{id}."


def slip_poster(channel: Any) -> SlipPoster | None:
    """Posting a public bet's slip in `channel` (placing.SlipPoster), mentioning
    no one; None without a channel. Discord refusing it (no access to the
    channel, say) is logged and the slip not posted."""
    if channel is None:
        return None

    async def post(parlay: Parlay) -> tuple[int, int] | None:
        try:
            message = await channel.send(embed=slip_embed(parlay), allowed_mentions=NO_PINGS)
        except discord.HTTPException as exc:
            log.info("couldn't post the slip of bet %s: %r", parlay.id, exc)
            return None
        return channel.id, message.id

    return post


def browser_button(url: str, label: str) -> discord.ui.Button[Any]:
    """A button opening a bet link. Only ever on an ephemeral message or a DM:
    the link is the member's secret."""
    return discord.ui.Button(label=label, url=url)


def receipt_view(url: str) -> discord.ui.View:
    """A placed bet's receipt's one button: BET_IN_BROWSER, to its link."""
    view = discord.ui.View(timeout=None)
    view.add_item(browser_button(url, BET_IN_BROWSER))
    return view


class ResultUnavailable(Exception):
    """The NHL's result of a game can't be read right now."""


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
    prefilled) and who sees the bet, a menu (Only me, or POST_TO_BOOKS). Sending it places the bet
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
        everyone = discord.SelectOption(label=POST_TO_BOOKS, value=PUBLIC_BET, default=state.public)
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
    """/bet's bet slip panel, an ephemeral message: the slip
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
    time.

    With bet links on (Parlays.bet_links_on), the panel has a bet link
    (`link`, its token) and an OPEN_IN_BROWSER button to it, still working
    once the panel closes; a bet placed here is attached to it, and the
    receipt's button opens that bet (Parlays.receipt_link).

    The link's draft is the slip (vezina-ojs.8), shared with the page: the
    panel keeps the `version` it last read or saved (None: no link to keep
    up with) and `saved`, the draft at that version. Every click first reads
    the link again (`sync`): the bet placed on the page turns the panel into
    its receipt; a slip changed there is taken back (CHANGED_IN_BROWSER), and
    when its legs changed the click is dropped and the panel shows the slip
    (an open menu was for the old legs). Each redraw saves a changed slip
    (`save`): a save refused because the page saved first shows the page's
    slip instead (this click's change lost). REFRESH just reads it again.
    Placing claims the link's draft at `version` as the bet is stored
    (links.claim): the panel and the page can't both place it. A link gone
    (revoked) leaves the panel on its own, as without links."""

    def __init__(
        self,
        cog: Parlays,
        command: discord.Interaction,
        state: BetSlip,
        link: str | None = None,
    ) -> None:
        self.closes = command.created_at + PANEL_LIFE  # before View reads `timeout`
        super().__init__()
        self.cog = cog
        self.command = command  # the /bet interaction: its message is the panel
        self.owner_id = command.user.id
        self.state = state
        self.link = link  # the panel's bet link token, a secret: never logged
        self.version = None if link is None else links.NEW_VERSION  # the link's, as last read
        self.saved = Draft()  # the link's draft at `version` (a new link's: an empty slip)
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

    def embed(self) -> discord.Embed:
        max_payout = self.cog.bot.config.parlays.max_payout
        return bet_slip_embed(self.state, max_payout=max_payout, closes=self.closes)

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
        else:
            self.add_item(PanelSelect(self))
            if state.mode == ADDING and not state.at_first_menu():
                self.add_item(PanelButton("Back", self.go_back))
            self.add_item(PanelButton("Back to slip", self.show_slip))
        if self.link is not None:
            self.add_item(PanelButton(REFRESH, self.refresh))
            self.add_item(browser_button(self.cog.link_url(self.link), OPEN_IN_BROWSER))

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(PANEL_NOT_YOURS, ephemeral=True)
        return False

    async def update(
        self, interaction: discord.Interaction, change: Callable[[datetime], Any]
    ) -> None:
        """Answer a click at once, then (under the lock) read the link's slip
        again (`sync`), take the games that started (`started_games`) off the slip, apply
        `change` (it may be awaitable; not when the slip's legs changed on
        the page) and redraw."""
        await interaction.response.defer()
        async with self.lock:
            if self.finished:
                return
            now = datetime.now(UTC)
            self.state.notes.clear()
            applies = await self.sync(interaction, now)
            if self.finished:  # placed on the page: the panel shows it
                return
            self.state.prune(now, await self.started_games(now))
            if applies:
                await discord.utils.maybe_coroutine(change, now)
            await self.show(interaction, now)

    async def started_games(self, now: datetime) -> set[int]:
        """The slip's and menus' games the NHL lists as started by `now`
        (Betting.nhl_started: its cached schedule)."""
        state = self.state
        held = list(chain(state.legs, state.offered, *state.props.values()))
        return await self.cog.betting().nhl_started(held, now)

    async def show(self, interaction: discord.Interaction, now: datetime) -> None:
        if not await self.save(interaction, now):  # placed on the page: the panel shows it
            return
        self.state.tidy()
        self.redraw()
        await interaction.edit_original_response(content=None, embed=self.embed(), view=self)

    # ---- the link's draft (vezina-ojs.8) ---------------------------------

    async def sync(self, interaction: discord.Interaction, now: datetime) -> bool:
        """The slip as the link has it now (`adopt`); True without a link.
        Returns whether the click still applies."""
        if self.link is None:
            return True
        link = await links.lookup(self.cog.bot.db, self.link, now)
        return await self.adopt(interaction, link, now)

    async def adopt(
        self, interaction: discord.Interaction, link: links.BetLink | None, now: datetime
    ) -> bool:
        """Take the link as read (`link`; None: no live link) into the panel:
        gone, the panel goes on alone; its bet placed, the panel shows it
        (`show_placed`, `finished`); its draft changed since `version`, the
        slip becomes it (BetSlip.load_draft, its legs priced again as the page
        prices them when they changed: Betting.draft_offers), with
        CHANGED_IN_BROWSER. Legs off the offer come off the panel's slip but
        stay on the link's (taken as `saved`): the odds may be unpriced only
        for now, and the page keeps them; a change made on the panel saves
        its slip. Returns whether the click still applies: not once placed or
        when the legs changed."""
        if link is None:
            self.drop_link()
            return True
        if link.parlay_id is not None:
            await self.show_placed(interaction, link.parlay_id)
            return False
        if link.version == self.version:
            return True
        draft = link.draft or Draft()
        self.version, self.saved = link.version, draft
        self.state.note(CHANGED_IN_BROWSER)
        if draft.legs != self.state.draft().legs:  # its legs as on offer now
            offered, problem = await self.cog.betting().draft_offers(draft, now)
            self.state.offered = offered
            if problem:
                self.state.note(problem)
        dropped = self.state.load_draft(draft, now)
        if dropped is None:
            return True
        if GONE_OFF_OFFER in dropped.values():  # not saved over the link's draft
            self.saved = self.state.draft()
        return False

    def drop_link(self) -> None:
        """The link is gone (revoked or expired): the panel goes on alone, as
        without links (a bet placed gets a link of its own: receipt_link)."""
        self.link = None
        self.version = None

    async def save(self, interaction: discord.Interaction, now: datetime) -> bool:
        """Save the slip's draft to the link when it changed, on the version
        last read. Refused (the page saved first, or placed it): the link
        as it is now is taken back (`adopt`), and this change is lost.
        Returns False when the bet was placed on the page (the panel shows it)."""
        draft = self.state.draft()
        if self.link is None or self.version is None or draft == self.saved:
            return True
        saved = await links.save_draft(self.cog.bot.db, self.link, draft, self.version, now)
        if isinstance(saved, links.Conflict):
            await self.adopt(interaction, saved.link, now)
            return not self.finished
        self.version, self.saved = saved, draft
        return True

    async def show_placed(self, interaction: discord.Interaction, parlay_id: int) -> None:
        """The link's bet was placed on the page: the panel becomes its
        receipt (PLACED_IN_BROWSER, its slip and BET_IN_BROWSER), nothing
        left to bet with."""
        self.finished = True
        self.stop()
        parlay = await store.get(self.cog.bot.db, parlay_id)
        kind = parlay.kind.lower() if parlay is not None else "bet"
        view = receipt_view(self.cog.link_url(self.link)) if self.link is not None else None
        await interaction.edit_original_response(
            content=PLACED_IN_BROWSER.format(kind=kind, id=parlay_id),
            embed=slip_embed(parlay) if parlay is not None else None,
            view=view,
        )

    async def refresh(self, interaction: discord.Interaction) -> None:
        """REFRESH: the slip as the link has it now, nothing else."""
        await self.update(interaction, lambda _now: None)

    async def choose(self, interaction: discord.Interaction, value: str) -> None:
        await self.update(interaction, lambda now: self.pick(value, now))

    async def pick(self, value: str, now: datetime) -> None:
        """A menu pick; Player bets fetch the game's props first."""
        if self.state.choose(value):
            await self.fetch_props(now)

    async def fetch_props(self, now: datetime) -> None:
        """The game's props, when the menu reached needs them (BetSlip.needs_props:
        Player bets, or Add player bet on the slip's game)."""
        if (game_id := self.state.needs_props()) is not None:
            found, teams, problem = await self.cog.betting().game_props(game_id, now)
            self.state.load_props(game_id, found, teams, problem)

    async def show_games(self, interaction: discord.Interaction) -> None:
        await self.update(interaction, self.reload_games)

    async def reload_games(self, now: datetime) -> None:
        """Add leg: the menus' odds as of now, then the first menu (a same game
        parlay's player bets: their props fetched)."""
        offered, problem = await self.cog.betting().panel_offers(now)
        self.state.offered = offered
        self.state.prune(now)
        if problem:
            self.state.note(problem)
        self.state.start_adding()
        await self.fetch_props(now)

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
        if self.link is not None:
            link = await links.lookup(self.cog.bot.db, self.link, datetime.now(UTC))
            if link is None:
                self.drop_link()
            elif link.version != self.version:  # show what changed first
                await self.update(interaction, lambda _now: None)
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
        place the slip through the shared placing path (placing.Betting.place),
        the panel becoming its receipt. Else nothing is placed and the panel
        says why and stays: a slip changed since the form opened (another sending re-priced
        it) is shown, a moved price shows the slip re-priced, a leg whose game
        started or that left the offer comes off. Nothing placed gives the
        placing cooldown back."""
        await interaction.response.defer()
        async with self.lock:
            if self.finished:
                await interaction.followup.send(PANEL_CLOSED, ephemeral=True)
                return
            now = datetime.now(UTC)
            state = self.state
            state.notes.clear()
            if not await self.sync(interaction, now):  # placed or changed on the page
                if not self.finished:
                    await self.show(interaction, now)
                return
            claimed = self.link is not None
            state.public = public
            placed = await self.place_slip(stake_text, shown, now)
            if placed is None:
                await self.sync(interaction, now)  # a claim refused: what the page did
                if not self.finished:
                    await self.show(interaction, now)
                return
            parlay, content = placed
            self.stop()
            if claimed:  # the bet is attached to the panel's link (links.claim)
                token = self.link
            else:
                token = await self.cog.receipt_link(self.owner_id, parlay.id, now)
            # the panel's message: ephemeral, the member's only
            receipt = receipt_view(self.cog.link_url(token)) if token is not None else None
            await interaction.edit_original_response(
                content=content, embed=slip_embed(parlay), view=receipt
            )

    async def place_slip(
        self,
        stake_text: str,
        shown: tuple[tuple[int, Selection, int], ...],
        now: datetime,
    ) -> tuple[Parlay, str] | None:
        """`submit`'s placing of the slip's draft (BetSlip.draft: its legs,
        stake and audience): (the bet, its receipt line), the panel then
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
        claim = None
        if self.link is not None and self.version is not None:
            claim = links.claim(self.cog.bot.db, self.link, self.owner_id, self.version, now)
        placed = False

        def stored() -> None:
            nonlocal placed
            placed = True

        try:
            placement = await self.cog.betting().place(
                self.owner_id,
                state.draft(),
                locked(state.legs),
                poster=self.cog.books_poster(),
                now=now,
                storing=self.storing,
                stored=stored,
                claim=claim,
            )
        except BaseException:
            if not placed:  # nothing stored (Betting.place): the panel goes on
                self.finished = False
            raise
        if placement.parlay is None:  # nothing stored
            self.finished = False
            if placement.gone:
                state.note(NOTHING_PLACED)
                state.drop(placement.gone)
            else:
                if placement.repriced is not None:  # a price moved: the slip re-priced
                    state.reprice(placement.repriced)
                state.note(placement.text)
            return None
        return placement.parlay, placement.text

    def storing(self) -> None:
        """Finished before the bet is stored: whatever fails once it is (a
        cancellation too), the panel can't place it a second time
        (`place_slip` opens it again only when nothing was stored)."""
        self.finished = True

    async def on_timeout(self) -> None:
        """Closed: disabled, through the command's own token (PANEL_LIFE)."""
        async with self.lock:
            if self.finished:
                return
            self.finished = True
            self.state.notes.clear()
            for item in self.children:
                if isinstance(item, discord.ui.Select | PanelButton):  # the link still works
                    item.disabled = True
            with contextlib.suppress(discord.HTTPException):
                await self.command.edit_original_response(
                    content=PANEL_EXPIRED, embed=self.embed(), view=self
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
    def __init__(self, bot: Vezina, odds: OddsService | None = None) -> None:
        self.bot = bot
        if odds is None:
            if bot.odds_db is None:  # bot.setup_hook opens it with [parlays] enabled
                raise RuntimeError("the odds cache isn't open: is [parlays] enabled?")
            # [bot] debug: the example games on offer too (vezina.parlays.example)
            service = ExampleOdds if bot.config.bot.debug else OddsService
            odds = service(bot.config, bot.db, bot.odds_db, rosters=bot.nhl.roster)
        self.odds = odds
        self.settle_lock = asyncio.Lock()  # one settlement pass at a time
        # a placing attempt per member every 15 s, from any of their panels
        # or bet pages (placing.Betting.cooldown)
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
        await self.post_three_stars(datetime.now(UTC))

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
        """Post the outcomes still due (a failed send, or a restart right after
        settling), each slip redrawn first (its edit may have been lost the
        same way), then grade every started game's pending legs, then settle
        any bet left decided but open (a restart between grading and settling)."""
        now = now or datetime.now(UTC)
        async with self.settle_lock:
            for parlay_id in await store.outcome_posts_due(self.bot.db, OUTCOME_TRIES):
                if (parlay := await store.get(self.bot.db, parlay_id)) is not None:
                    await self.edit_slip(parlay)
                    await self.post_outcome(parlay, now)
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
        The boxscore is read only when a player prop is ready to grade. The
        debug example games are never graded here (/debug settle-example)."""
        db = self.bot.db
        if example.is_example(game_id):
            return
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
        void_after = self.void_after()
        verdicts: list[tuple[PlacedLeg, Verdict]] = []
        for placed in legs:
            if props_wait and placed.leg.selection.is_prop:
                continue
            verdict = settlement.leg_verdict(placed.leg, result, now, void_after, stats)
            if verdict is not None:
                verdicts.append((placed, verdict))
        await self.grade_legs(game_id, verdicts, now)

    def void_after(self) -> timedelta:
        return timedelta(hours=self.bot.config.parlays.void_after_hours)

    async def grade_legs(
        self, game_id: int, verdicts: Sequence[tuple[PlacedLeg, Verdict]], now: datetime
    ) -> list[int]:
        """Write each leg's verdict (settlement.leg_verdict; a void journaled),
        then settle and show each bet touched. Returns those bets' ids."""
        db = self.bot.db
        touched: list[int] = []
        for placed, (grade, void_reason) in verdicts:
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
        return touched

    async def settle(self, parlay_id: int, now: datetime) -> None:
        """Settle the bet if its legs decide it (paid once), then show it: the
        public slip edited and, once settled, its outcome posted
        (`post_outcome`), or the owner DM'd when a private bet settles.
        Callers hold settle_lock."""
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
            if settled is not None:
                await self.post_outcome(parlay, now)
        elif settled is not None and self.bot.config.parlays.dm_results:
            await self.dm(parlay, settled_text(parlay))

    # ---- the daily Three Stars (vezina.parlays.stars) -----------------------

    async def post_three_stars(self, now: datetime) -> None:
        """Post yesterday's Three Stars in #the-books once they are due
        (stars.ready), mentioning no one; the day is marked done only once
        posted, or when it has no star (nobody won, or the winners left), so
        it is never posted twice. A missing channel or a failed send is tried
        again next sweep, while the day is still yesterday; so is a guild
        whose members aren't all cached yet (not chunked: a winner missing
        from the cache isn't one who left)."""
        db = self.bot.db
        day = stars.due_day(now)
        if await store.three_stars_done(db, day):
            return
        found = await store.last_leg_between(db, *stars.day_bounds(day))
        bets = stars.of_day(found, day, debug=self.bot.config.bot.debug)
        if not stars.ready(day, now, bets):
            return
        guild = main_guild(self.bot)
        if guild is None or not guild.chunked:
            return
        top = stars.three_stars(bets, lambda user_id: guild.get_member(user_id) is not None)
        if not top:
            await store.mark_three_stars(db, day, now)
            return
        channel = live_text_channel(guild, names.THE_BOOKS)
        if channel is None:
            log.info("no #%s for the Three Stars of %s", names.THE_BOOKS, day)
            return
        text = stars.stars_text(day, top, stars.still_open(bets))
        try:
            message = await channel.send(text, allowed_mentions=NO_PINGS)
        except discord.HTTPException as exc:
            log.warning("couldn't post the Three Stars of %s: %r", day, exc)
            return
        await store.mark_three_stars(db, day, now, format_ref(channel.id, message.id))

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

    async def post_outcome(self, parlay: Parlay, now: datetime) -> None:
        """Post a settled public bet's outcome (view.outcome_text) as a reply
        to its slip, mentioning no one; the one way every settling path
        (sweep, GAME_FINAL, /debug settle-example, /bet-void) posts it. Only
        while it is due (store.outcome_post_due: queued as the bet settled,
        not yet posted, fewer than OUTCOME_TRIES failed sends) and marked
        posted only once sent, so it goes out once; a failed send is tried
        again by the next sweeps. Failures are logged, never raised. Callers
        hold settle_lock (no two tasks send it at once)."""
        db = self.bot.db
        if not await store.outcome_post_due(db, parlay.id, OUTCOME_TRIES):
            return
        ref = parse_ref(parlay.message)
        try:
            if ref is None:
                raise ValueError(f"no slip message: {parlay.message!r}")
            message = await self.send_outcome(parlay, *ref)
        except Exception as exc:  # a Discord or network failure: settlement goes on
            tries = await store.outcome_post_failed(db, parlay.id)
            if tries >= OUTCOME_TRIES:
                log.warning("gave up posting the outcome of bet %s: %r", parlay.id, exc)
            else:
                log.info("couldn't post the outcome of bet %s: %r", parlay.id, exc)
            return
        await store.mark_outcome_posted(db, parlay.id, now, ref[0], message.id)

    async def send_outcome(
        self, parlay: Parlay, channel_id: int, message_id: int
    ) -> discord.Message:
        """Send the outcome post in the slip's channel, replying to the slip
        (a deleted slip: Discord posts it plainly, fail_if_not_exists off);
        a reply Discord refuses (say, no Read Message History) is sent as a
        plain message instead. Returns the message sent; raises on failure."""
        channel = self.bot.get_partial_messageable(channel_id)
        text = outcome_text(parlay)
        slip = discord.MessageReference(
            message_id=message_id, channel_id=channel_id, fail_if_not_exists=False
        )
        try:
            return await channel.send(
                text, reference=slip, mention_author=False, allowed_mentions=NO_PINGS
            )
        except discord.HTTPException as exc:
            log.info("couldn't reply to the slip of bet %s: %r", parlay.id, exc)
        return await channel.send(text, allowed_mentions=NO_PINGS)

    async def dm(self, parlay: Parlay, text: str) -> None:
        """DM the bet's owner `text` and its slip; closed DMs (any failure) are
        skipped: settlement and voids go on."""
        try:
            user = self.bot.get_user(parlay.user_id) or await self.bot.fetch_user(parlay.user_id)
            await user.send(text, embed=slip_embed(parlay))
        except Exception as exc:
            log.info("couldn't DM %s about bet %s: %r", parlay.user_id, parlay.id, exc)

    # ---- placing (vezina.parlays.placing) ------------------------------------

    def betting(self) -> Betting:
        """Placing and the slip's offers, shared with the bet page: today's
        [parlays] and the member's shared placing cooldown (`placing`)."""
        return Betting(
            db=self.bot.db,
            odds=self.odds,
            nhl=self.bot.nhl,
            config=self.bot.config.parlays,
            cooldown=self.placing,
            journal=partial(record, self.bot),
        )

    def books_poster(self) -> SlipPoster | None:
        """Where a public bet placed on the panel or the bet page posts its slip
        (vezina-ojs.3, vezina-8qh): #the-books, where /bet's guide is
        (`slip_poster`); None when the channel is missing (the bet is placed,
        its slip not posted)."""
        guild = main_guild(self.bot)
        channel = live_text_channel(guild, names.THE_BOOKS) if guild is not None else None
        return slip_poster(channel)

    # ---- bet links (vezina.web.links) ----------------------------------------

    def bet_links_on(self) -> bool:
        """Whether bets get links to the bet page: [web] enabled and the page
        served (cogs.web's listener up). Off: no link buttons and no rows."""
        if not self.bot.config.web.enabled:
            return False
        web: Web | None = loaded_cog(self.bot, "Web")
        return web is not None and web.runner is not None

    def link_url(self, token: str) -> str:
        return links.url(self.bot.config.web.public_url, token)

    async def panel_link(self, user_id: int, now: datetime) -> str | None:
        """A /bet panel's bet link token (its slip starts empty on the page,
        like the panel's), or None with bet links off. The member's older
        draft links are revoked (links.revoke_drafts): an older panel goes on
        without its link (BetPanel.drop_link)."""
        if not self.bet_links_on():
            return None
        await links.revoke_drafts(self.bot.db, user_id)
        return await links.create(self.bot.db, user_id, now, self.bot.config.web.link_hours)

    async def receipt_link(self, user_id: int, parlay_id: int, now: datetime) -> str | None:
        """The link token of a bet just placed from a panel without a link (a
        panel's own link shows its bet: links.claim): a new one. None with bet
        links off, or when it fails (logged: the bet is placed all the same)."""
        if not self.bet_links_on():
            return None
        try:
            return await links.link_placed(self.bot.db, user_id, parlay_id, now)
        except Exception:
            log.exception("the link of bet %s failed", parlay_id)
            return None

    # ---- member commands -------------------------------------------------

    @app_commands.command(name="odds", description="Odds of the upcoming games")
    @app_commands.guild_only()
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
            f"Prices {age_text(board.age(now))} old. Bet with `/bet`: "
            "one leg is a game bet, more make a parlay."
        )
        if self.odds.props_offered():
            notes.append("Player props (goals, points, shots, saves...): `/props`.")
        embed.description = "\n".join(notes)
        await answer(interaction, public, embed=embed)

    async def upcoming_games(self, now: datetime) -> list[NHLGame]:
        """The games not started that start within PROPS_WINDOW, soonest first."""
        games = await self.odds.bet_games(now)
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

    @app_commands.command(
        name="props", description="A game's player props: goals, points, shots, saves"
    )
    @app_commands.guild_only()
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
                f"Prices {age_text(board.age(now))} old. Bet in `/bet`. A parlay takes "
                "one leg per game; a same game parlay combines one game's bets."
            )
        embed.description = "\n".join(notes)
        await answer(interaction, public, embed=embed)

    @app_commands.command(
        name="bet", description="A bet slip to fill from menus: games, bets and odds, then place it"
    )
    @app_commands.guild_only()
    @per_member()
    async def bet_command(self, interaction: discord.Interaction) -> None:
        await self.open_panel(interaction)

    async def open_panel(self, interaction: discord.Interaction) -> None:
        """Answer `interaction` with its member's own bet slip panel: /bet, or
        a click on the !bet macro's button (cogs.macros)."""
        await interaction.response.defer(ephemeral=True, thinking=True)  # the panel
        user = interaction.user.id
        if (error := await onboarding_error(self.bot.db, user, "betting")) is not None:
            await interaction.followup.send(error, ephemeral=True)
            return
        now = datetime.now(UTC)
        betting = self.betting()
        offered, problem = await betting.panel_offers(now)
        parlays = self.bot.config.parlays
        state = BetSlip(
            parlays.max_legs,
            self.odds.props_offered(),
            offered,
            same_game_factor_milli=betting.same_game_factor(),
        )
        state.start_adding()  # an empty slip opens on its game menu
        state.tidy()
        if state.mode != ADDING:
            text = " ".join(filter(None, (NOTHING_TO_BET, problem)))
            await interaction.followup.send(text, ephemeral=True)
            return
        link = await self.panel_link(user, now)
        panel = BetPanel(self, interaction, state, link)
        await interaction.followup.send(embed=panel.embed(), view=panel, ephemeral=True)

    @app_commands.command(name="bets", description="Your bets still open")
    @app_commands.guild_only()
    @app_commands.describe(public=PUBLIC)
    async def open_command(self, interaction: discord.Interaction, public: bool = False) -> None:
        await interaction.response.defer(ephemeral=not public, thinking=True)
        embed = await self.open_bets_embed(interaction.user, public)
        await answer(interaction, public, embed=embed)

    async def open_bets_embed(
        self, member: discord.User | discord.Member, public: bool
    ) -> discord.Embed:
        """/bets' answer (the !bets macro's too): `member`'s open bets."""
        bets = await store.open_for(self.bot.db, member.id)
        whose = f"{member.display_name}'s" if public else "Your"
        return bets_embed(
            f"{whose} open bets",
            bets,
            description="" if bets else "No open bets: `/odds`, then `/bet`.",
        )

    @app_commands.command(
        name="bet-history", description="Your settled bets, newest first, and your record"
    )
    @app_commands.guild_only()
    @app_commands.describe(page="Page (10 bets a page, 1 = the newest)", public=PUBLIC)
    async def history_command(
        self,
        interaction: discord.Interaction,
        page: app_commands.Range[int, 1, 10_000] = 1,
        public: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=not public, thinking=True)
        embed = await self.history_embed(interaction.user, page, public)
        await answer(interaction, public, embed=embed)

    async def history_embed(
        self, member: discord.User | discord.Member, page: int, public: bool
    ) -> discord.Embed:
        """/bet-history's answer (the !bethistory macro's too, page 1):
        `member`'s settled bets on `page` and their record."""
        db = self.bot.db
        bets = await store.history(db, member.id, page - 1)
        summary = record_text(await store.stats(db, member.id))
        if not bets:
            summary += "\nNo settled bets" + (" on this page." if page > 1 else " yet.")
        footer = f"Page {page}"
        if len(bets) == store.HISTORY_PAGE:
            footer += f" · older: /bet-history page:{page + 1}"
        whose = f"{member.display_name}'s" if public else "Your"
        return bets_embed(f"{whose} betting history", bets, description=summary, footer=footer)

    @app_commands.command(name="balance", description="Your points: cash, shares, open bets")
    @app_commands.describe(public=PUBLIC)
    @app_commands.guild_only()
    async def balance(self, interaction: discord.Interaction, public: bool = False) -> None:
        await interaction.response.defer(ephemeral=not public, thinking=True)
        balance = await self.balance_answer(interaction.user, public)
        if isinstance(balance, str):
            await refuse(interaction, public, balance)
        else:
            embed, file = balance
            await answer(interaction, public, embed=embed, file=file)

    async def balance_answer(
        self, member: discord.User | discord.Member, public: bool
    ) -> str | tuple[discord.Embed, discord.File]:
        """/balance's answer (the !balance macro's too): `member`'s wallet with
        a chart of their net worth over the last 14 days (`balance_chart`), or
        why it can't be shown."""
        db, user = self.bot.db, member.id
        if (error := await onboarding_error(db, user, "playing")) is not None:
            return error
        game: Stocks | None = loaded_cog(self.bot, "Stocks")
        try:
            if game is not None:
                price = await game.current_prices()
            else:
                price = await stocks.latest_prices(db)
        except httpx.HTTPError:
            return NHL_DOWN
        account = await stocks.account(db, user)
        bets = await store.open_for(db, user)
        shares = market.holdings_value(account.holdings, price)
        whose = f"{member.display_name}'s" if public else "Your"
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
            text="One wallet for the stocks game and bets; open bets count at their stake. "
            f"Everyone gets {market.DAILY_INCOME} points every day at 9 AM Mountain time."
        )
        png = await self.balance_chart(member, account, price)
        embed.set_image(url=f"attachment://{BALANCE_CHART}")
        return embed, discord.File(io.BytesIO(png), filename=BALANCE_CHART)

    async def balance_chart(
        self, member: discord.User | discord.Member, account: stocks.Account, price: dict[str, int]
    ) -> bytes:
        """`member`'s net worth over the last stocks.worth.WINDOW (since the
        account opened, if later) as a ticker-style chart (stocks.chart)."""
        db, now = self.bot.db, datetime.now(UTC)
        start = now - worth.WINDOW
        opened = await stocks.created_at(db, member.id)
        if opened is not None and opened > start:
            start = min(opened, now)
        history = worth.worth_history(
            account.cash,
            account.holdings,
            account.open_stakes,
            await stocks.changes_since(db, member.id, start),
            await stocks.histories(db),
            price,
            start,
            now,
        )
        days = (now - start).days
        span = "today" if days < 1 else f"last {days} day{'s' if days > 1 else ''}"
        return await asyncio.to_thread(
            chart.render,
            member.display_name[:BALANCE_NAME_MAX],
            f"Net worth, {span}",
            BALANCE_RGB,
            history,
            None,
            now,
            history[-1][1] - history[0][1],
        )

    # ---- moderator commands ----------------------------------------------

    @app_commands.command(
        name="bet-void", description="Void a bet or one leg: refund or leg dropped (moderators)"
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(MODERATOR)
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
            f"{after.kind.lower()} #{after.id}: {reason} ({result_text(after)}) (/bet-void)"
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
            async with self.settle_lock:  # posted when the void settled the bet
                await self.post_outcome(after, now)
        elif self.bot.config.parlays.dm_results:
            await self.dm(after, voided_text(after, leg, reason))
        await interaction.followup.send(f"Done. {result_text(after)}.", ephemeral=True)

    @app_commands.command(
        name="bet-status", description="The odds source, its calls and credits (moderators)"
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(MODERATOR)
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
