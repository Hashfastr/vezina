"""Placing a bet slip, and what its menus list, for every front end: the
/bet panel (cogs.parlays BetPanel) and the bet page (vezina-ojs) call the
same `Betting`, so the page adds no betting rule of its own. No Discord
types: a public bet's slip is posted through a `SlipPoster` the front end
gives.

`Betting` is what placing needs from the bot (the database, the odds
service, the NHL's schedule, [parlays], the shared placing cooldown and the
journal); cogs.parlays makes one (Parlays.betting) for each use, so a
config change applies at once.

- What the menus list: `panel_offers` (the games' odds, refreshed first when
  stale and allowed, and the player props already fetched), `game_props`
  (one game's props, fetched as /props fetches them, with their players'
  teams), `draft_offers` (what a saved draft's legs are priced from, on the
  panel and the page alike: the menus' offers, its player bets' props
  refreshed).
- `place`, the one way to place (a draft.Draft, the slip's lasting state, at
  the prices the member agreed to): the member's `cooldown` (one placing
  attempt every 15 s, from the panel or the page: the same Cooldown, so it
  also keeps two front ends from placing one slip twice at once), onboarding,
  `prepare` (the legs priced again from the odds of the moment, refreshed
  when stale and allowed; every rule: rules.slip_error), then a price that
  moved since is refused (ODDS_MOVED, `Placement.repriced`), then the
  `clock` is read again: a leg whose game started meanwhile (by the NHL's
  start `prepare` priced it with) places nothing (GONE_STARTED); else `storing`
  (the front end marks its slip placed: whatever fails once the bet is
  stored, it can't place it a second time) and `commit` (store.place
  checks the cash and open-bet limit again; the front end's `claim`, in the
  same transaction: a bet link's draft placed once, vezina.web.links claim;
  the journal; a public bet's slip posted; `stored` once its transaction
  is done), the bet placed at that clock reading. Nothing placed (refused,
  the NHL unreachable, onboarding, an error) gives the cooldown back: it
  counts only placing attempts in progress and bets placed. `place` raises
  with nothing stored, or cancelled (asyncio) once the bet is: that bet
  keeps the cooldown, and `stored` tells the front end it was placed.
- The menus never list a game the NHL lists as started (`nhl_started`):
  `panel_offers` leaves them out, and the front ends take a slip's legs on
  them off as they take those past the odds' start.

Both front ends post a public bet's slip in #the-books (names.THE_BOOKS,
where /bet's guide is; vezina-8qh), a missing channel being a failed post. Placing sends no DM:
a private bet's owner hears when it settles ([parlays] dm_results).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from vezina import names
from vezina.config import ParlaysConfig
from vezina.db import Database
from vezina.nhl.client import NHLClient
from vezina.nhl.models import PRE_GAME_STATES, ScheduledGame
from vezina.odds.service import PROPS_UNAVAILABLE, OddsService
from vezina.onboarding.store import onboarding_error
from vezina.parlays import example, offers, store, tree
from vezina.parlays.draft import Draft
from vezina.parlays.offers import Offer
from vezina.parlays.rules import (
    Limits,
    Selection,
    Slip,
    factor_milli,
    has_started,
    slip_error,
    started_error,
)
from vezina.parlays.store import BetError, Parlay
from vezina.parlays.tree import GONE_OFF_OFFER, GONE_STARTED
from vezina.services.cooldowns import Cooldown, wait_text
from vezina.stocks import store as stocks

log = logging.getLogger(__name__)
NOT_PLACED = "Not placed:"
NHL_DOWN = "Couldn't reach the NHL right now; try again in a minute."
ODDS_MOVED = "Not placed: the odds changed since you looked. Check them and place again."
SLIP_TAKEN = f"{NOT_PLACED} your slip changed or was placed elsewhere meanwhile."
# what became of a public bet's slip (Betting.post_slip), and the receipt's words
POSTED = "posted"
UNRECORDED = "unrecorded"  # posted, but it won't show the result
NOT_POSTED = "not_posted"
POST_TEXTS = {
    POSTED: f"Its slip is posted in #{names.THE_BOOKS}.",
    UNRECORDED: f"Its slip is posted in #{names.THE_BOOKS}, but it won't show the result.",
    NOT_POSTED: f"It couldn't be posted in #{names.THE_BOOKS}, so only you see it.",
}

# Posts a public bet's slip for everyone: where it was posted, (channel id,
# message id), for its result to be shown there; None when it couldn't be
# (told the logs, not raised).
SlipPoster = Callable[[Parlay], Awaitable[tuple[int, int] | None]]
# Claims the bet just stored (its id) for the slip placed, in the transaction
# storing it: False refuses it, and nothing is stored (Placement.taken).
Claim = Callable[[int], Awaitable[bool]]


class _Refused(Exception):
    """A claim refused the bet: rolls its storing back."""


@dataclass(frozen=True)
class Prepared:
    """A slip priced from the odds of the moment, or why it can't be placed
    (member-facing, as shown) and, among its legs, those gone for good: {leg
    index: why} (off the offer, or their game started)."""

    slip: Slip | None
    error: str | None
    gone: dict[int, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Placement:
    """What placing a slip came to: the bet and its receipt line, or why
    nothing was placed (`text`, member-facing), with the legs gone for good
    ({leg index: why}: take them off) or the legs priced again when a price
    moved (show them)."""

    parlay: Parlay | None
    text: str
    gone: dict[int, str] = field(default_factory=dict)
    repriced: Slip | None = None
    taken: bool = False  # the claim refused it: the slip changed or was placed elsewhere


@dataclass(frozen=True)
class Betting:
    """What placing needs from the bot (see the module)."""

    db: Database
    odds: OddsService
    nhl: NHLClient
    config: ParlaysConfig
    cooldown: Cooldown  # a placing attempt per member every 15 s, from any front end
    journal: Callable[..., object]  # vezina.modlog.record, the bot given
    # read again just before a bet is stored: its placed_at, and puck drop's last check
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))

    def limits(self) -> Limits:
        return Limits.of(self.config)

    def same_game_factor(self) -> int:
        """[parlays] same_game_factor in thousandths: what a same game parlay
        placed now is priced with (and keeps)."""
        return factor_milli(self.config.same_game_factor)

    # ---- what the menus list ---------------------------------------------

    async def panel_offers(self, now: datetime) -> tuple[list[Offer], str | None]:
        """What the slip's menus list: the games' odds (refreshed first
        when stale and allowed, as for /odds) and the player props
        already fetched, but for the games the NHL lists as started
        (`nhl_started`); and why the odds couldn't be refreshed, if so."""
        board = await self.odds.fresh_quotes(now)
        offered = offers.offers(board.quotes)
        if self.odds.props_offered():
            offered += offers.prop_offers(await self.odds.prop_quotes(now))
        started = await self.nhl_started(offered, now)
        return [o for o in offered if o.game_id not in started], board.problem

    async def game_props(
        self, game_id: int, now: datetime
    ) -> tuple[list[Offer], dict[int, str], str | None]:
        """A game's player props for the slip's Player bets, fetched as
        /props fetches them (OddsService.fresh_props: its window, budget
        and pacing, and its member-facing reasons), with their players' teams
        from the NHL rosters: (props, {player id: team}, why there are none).
        A failure is logged, and the member told props are unavailable."""
        try:
            game = next((g for g in await self.odds.bet_games(now) if g.game_id == game_id), None)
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

    async def draft_offers(self, draft: Draft, now: datetime) -> tuple[list[Offer], str | None]:
        """What a draft's legs are priced from, for the panel and the page
        alike, and why some odds couldn't be refreshed: the menus' offers
        (`panel_offers`, player props from the cache only) after the draft's
        player bets' games' props refreshed as placing refreshes them
        (`offered_now`: fresh_props, its window, budget and pacing), so a
        player-bet leg stays on offer past the cache's age and is shown at
        the price placing takes (found first). Neither lists a game the NHL
        lists as started (`nhl_started`)."""
        offered, problem = await self.panel_offers(now)
        props = [pick for pick in draft.picks() if pick is not None and pick[1].is_prop]
        if not props:
            return offered, problem
        fresh, props_problem = await self.offered_now(props, now)
        started = await self.nhl_started(fresh, now)
        fresh = [o for o in fresh if o.game_id not in started]
        problems = [text for text in (problem, props_problem) if text]
        return fresh + offered, " ".join(dict.fromkeys(problems)) or None

    # ---- placing ---------------------------------------------------------

    async def nhl_games(self, offered: Sequence[Offer]) -> dict[int, ScheduledGame]:
        """The NHL's schedule entries of the offers' games (their state and
        start): this week's schedule, plus the day of any game it misses. The
        debug example games' are their own (no NHL call for them)."""
        found = {
            o.game_id: example.scheduled_game(o.game_id, o.start)
            for o in offered
            if example.is_example(o.game_id)
        }
        if found and all(example.is_example(o.game_id) for o in offered):
            return found
        found.update({g.id: g for g in await self.nhl.schedule()})
        missing = {
            o.start.astimezone(offers.EASTERN).date() for o in offered if o.game_id not in found
        }
        for day in sorted(missing):
            found.update({g.id: g for g in await self.nhl.schedule(day)})
        return found

    async def nhl_started(self, offered: Sequence[Offer], now: datetime) -> set[int]:
        """The games of `offered` the NHL's schedule (`nhl_games`, its cached
        requests) lists as started by `now`: no longer pre-game, or past the
        NHL's start (earlier than the odds' at times), as placing checks
        them. A game it doesn't list isn't among them (placing refuses it);
        the NHL unreachable, none is (logged: placing refuses then too)."""
        if not offered:
            return set()
        try:
            games = await self.nhl_games(offered)
        except httpx.HTTPError as exc:
            log.warning("the NHL schedule for the bet menus failed: %r", exc)
            return set()
        return {
            game.id
            for game in games.values()
            if now >= game.start_utc or game.state not in PRE_GAME_STATES
        } & {o.game_id for o in offered}

    async def offered_now(
        self, picks: Sequence[tuple[int, Selection]], now: datetime
    ) -> tuple[list[Offer], str | None]:
        """What the picks can be priced from now: the game markets (only if a
        pick is one) and each picked game's player props, each refreshed
        first when stale and allowed, and why some couldn't be (member-facing)."""
        offered: list[Offer] = []
        problems: list[str] = []
        if any(not selection.is_prop for _, selection in picks):
            board = await self.odds.fresh_quotes(now)
            offered += offers.offers(board.quotes)
            problems += [board.problem] if board.problem else []
        prop_games = sorted({game_id for game_id, selection in picks if selection.is_prop})
        if prop_games:
            upcoming = {g.game_id: g for g in await self.odds.bet_games(now)}
            for game_id in prop_games:
                if (game := upcoming.get(game_id)) is None:
                    continue  # not an NHL game any more: not on offer
                props = await self.odds.fresh_props(game, now)
                offered += offers.prop_offers(props.quotes)
                problems += [props.problem] if props.problem else []
        return offered, " ".join(dict.fromkeys(problems)) or None

    async def prepare(
        self,
        user_id: int,
        stake: int,
        picks: Sequence[tuple[int, Selection] | None],
        now: datetime,
    ) -> Prepared:
        """Price the picked legs (None: a pick that isn't one, never on
        offer) from the odds of the moment (refreshed first when stale and
        allowed) and check the slip against every rule. Legs all on one game
        make a same game parlay, priced with today's factor (one leg alone is
        a game or player bet)."""
        known = [pick for pick in picks if pick is not None]
        offered, problem = await self.offered_now(known, now)
        why = f" {problem}" if problem else ""
        found = [None if pick is None else offers.find(offered, *pick) for pick in picks]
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
            return Prepared(None, text, gone)
        try:
            games = await self.nhl_games(chosen)
        except httpx.HTTPError:
            return Prepared(None, f"{NOT_PLACED} {NHL_DOWN}")
        legs = tuple(
            o.leg(games[o.game_id].start_utc if o.game_id in games else o.start) for o in chosen
        )
        slip = Slip(legs, stake, tree.same_game_factor(legs, self.same_game_factor()))
        account = await stocks.account(self.db, user_id)  # opens it: placing needs it
        game_states = {game_id: g.state for game_id, g in games.items()}
        error = slip_error(
            slip,
            now=now,
            cash=account.cash,
            open_count=len(await store.open_for(self.db, user_id)),
            game_states=game_states,
            limits=self.limits(),
        )
        if error is None:
            return Prepared(slip, None)
        started = {
            n: GONE_STARTED for n, leg in enumerate(legs) if has_started(leg, now, game_states)
        }
        return Prepared(None, f"{NOT_PLACED} {error}{why}", started)

    async def place(
        self,
        user_id: int,
        draft: Draft,
        agreed: Sequence[tuple[int, Selection, int]],
        *,
        poster: SlipPoster | None,
        now: datetime,
        storing: Callable[[], None] | None = None,
        stored: Callable[[], None] | None = None,
        claim: Claim | None = None,
    ) -> Placement:
        """Place the draft (its legs, at its stake, public or not) if its legs
        are still at the prices the member agreed to (`agreed`:
        tree.locked of the legs shown), posting a public bet's slip with
        `poster` (None: nowhere to post it); `claim` (a bet link's: the draft
        placed once) runs as the bet is stored, `storing` just before,
        `stored` once its transaction is done. Raises with nothing stored,
        or cancelled once it is (after `stored`). See the module."""
        if draft.stake is None:
            raise ValueError("a draft is placed at its stake")
        if (wait := self.cooldown.wait(user_id, now)) is not None:
            return Placement(None, wait_text(wait.total_seconds()))
        placed = False

        def on_stored() -> None:
            nonlocal placed
            placed = True
            if stored is not None:
                stored()

        try:
            placement = await self.try_placing(
                user_id, draft, draft.stake, agreed, poster, now, storing, on_stored, claim
            )
        except BaseException:
            if not placed:  # nothing stored: the attempt doesn't count
                self.cooldown.forget(user_id)
            raise
        if placement.parlay is None:  # nothing placed
            self.cooldown.forget(user_id)
        return placement

    async def try_placing(
        self,
        user_id: int,
        draft: Draft,
        stake: int,
        agreed: Sequence[tuple[int, Selection, int]],
        poster: SlipPoster | None,
        now: datetime,
        storing: Callable[[], None] | None,
        stored: Callable[[], None],
        claim: Claim | None,
    ) -> Placement:
        """`place` once the cooldown is charged: onboarding, `prepare`, the
        agreed prices and puck drop checked again, then `commit`."""
        if (error := await onboarding_error(self.db, user_id, "betting")) is not None:
            return Placement(None, error)
        prepared = await self.prepare(user_id, stake, draft.picks(), now)
        if prepared.slip is None:
            return Placement(None, prepared.error or NOT_PLACED, gone=prepared.gone)
        if tree.locked(prepared.slip.legs) != tuple(agreed):
            return Placement(None, ODDS_MOVED, repriced=prepared.slip)
        at = self.clock()  # refreshing the odds and the NHL's schedule took time
        legs = prepared.slip.legs
        started = {n: GONE_STARTED for n, leg in enumerate(legs) if at >= leg.start}
        if started:
            text = f"{NOT_PLACED} {started_error(legs[min(started)])}"
            return Placement(None, text, gone=started)
        if storing is not None:
            storing()
        return await self.commit(user_id, prepared.slip, draft.public, poster, at, stored, claim)

    async def commit(
        self,
        user_id: int,
        slip: Slip,
        public: bool,
        poster: SlipPoster | None,
        at: datetime,
        stored: Callable[[], None],
        claim: Claim | None,
    ) -> Placement:
        """Place a slip `prepare` priced, `at` (its placed_at): debit and
        record it (store.place checks again what another task could change:
        the cash, the open-bet limit) and `claim` it in the same transaction,
        then `stored`, journal it and post a public bet's slip. Refused by
        store.place (BetError) or the claim: nothing stored. Raises with
        nothing stored, or (cancelled: a failed journal or post is logged)
        after `stored`."""
        try:
            async with self.db.transaction():
                placed = await store.place(
                    self.db,
                    user_id,
                    slip,
                    max_open=self.config.max_open,
                    max_payout=self.config.max_payout,
                    at=at,
                )
                if claim is not None and not await claim(placed.id):
                    raise _Refused
        except BetError as exc:
            return Placement(None, f"{NOT_PLACED} {exc}")
        except _Refused:
            return Placement(None, SLIP_TAKEN, taken=True)
        stored()
        try:
            self.journal(
                "parlay_placed",
                parlay_id=placed.id,
                user_id=placed.user_id,
                stake=placed.stake,
                odds_milli=placed.odds_milli,
                legs=len(placed.legs),
                same_game_factor_milli=placed.same_game_factor_milli,
                public=public,
            )
        except Exception:
            log.exception("journaling bet %s failed", placed.id)
        content = f"Placed: {placed.kind.lower()} #{placed.id}."
        if not public:
            return Placement(placed, content)
        posted = await self.post_slip(placed, poster)
        return Placement(placed, f"{content} {POST_TEXTS[posted]}")

    async def post_slip(self, parlay: Parlay, poster: SlipPoster | None) -> str:
        """Post a public bet's slip (edited as it settles): POSTED,
        UNRECORDED or NOT_POSTED. The bet is placed already: a failure is
        logged and said, never raised."""
        if poster is None:
            return NOT_POSTED
        try:
            where = await poster(parlay)
        except Exception:
            log.exception("posting the slip of bet %s failed", parlay.id)
            return NOT_POSTED
        if where is None:
            return NOT_POSTED
        try:
            await store.set_message(self.db, parlay.id, *where)
        except Exception:
            log.exception("recording the posted slip of bet %s failed", parlay.id)
            return UNRECORDED
        return POSTED
