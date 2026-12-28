import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from vezina.config import ParlaysConfig
from vezina.nhl.models import ScheduledGame
from vezina.odds.cache import Event, Price, PropPrice, PropQuote, Quote
from vezina.odds.providers import NHLGame
from vezina.odds.service import OddsBoard, PropBoard
from vezina.onboarding import store as profiles
from vezina.parlays import store
from vezina.parlays.draft import Draft
from vezina.parlays.offers import offers, prop_offers
from vezina.parlays.placing import (
    NOT_POSTED,
    ODDS_MOVED,
    POST_TEXTS,
    POSTED,
    SLIP_TAKEN,
    UNRECORDED,
    Betting,
)
from vezina.parlays.rules import MONEYLINE, Selection
from vezina.parlays.tree import GONE_OFF_OFFER, GONE_STARTED, locked, price
from vezina.services.cooldowns import Cooldown
from vezina.stocks import market
from vezina.stocks import store as stocks
from vezina.web import links

NOW = datetime(2026, 12, 27, 0, tzinfo=UTC)
START = NOW + timedelta(hours=2)
FETCHED = NOW - timedelta(minutes=5)
A, B = 2026020500, 2026020501  # BOS @ TOR, COL @ MIN
MATTHEWS = 8479318


def event(game_id: int) -> Event:
    away, home = ("BOS", "TOR") if game_id == A else ("COL", "MIN")
    return Event("nhl", str(game_id), away, home, START, game_id)


def quote(game_id: int, outcome: str, odds: int) -> Quote:
    e = event(game_id)
    return Quote(e, Price(e.event_id, MONEYLINE, outcome, None, odds, "dk"), FETCHED)


def matthews_points(odds: int = 2050) -> PropQuote:
    e = event(A)
    points = PropPrice(e.event_id, "points", MATTHEWS, "Auston Matthews", "over", 1.5, odds, "dk")
    return PropQuote(e, points, FETCHED)


def board(tor_odds: int = 1666) -> OddsBoard:
    quotes = (quote(A, "BOS", 2300), quote(A, "TOR", tor_odds), quote(B, "COL", 1800))
    return OddsBoard(quotes, FETCHED, False, None)


@pytest.fixture
async def betting(db):
    await profiles.assume_defaults(db, 1)
    await profiles.complete_onboarding(db, 1)
    odds = SimpleNamespace(
        fresh_quotes=AsyncMock(return_value=board()),
        props_offered=lambda: True,
        prop_quotes=AsyncMock(return_value=[matthews_points()]),
        bet_games=AsyncMock(return_value=[NHLGame(A, "BOS", "TOR", START)]),
        fresh_props=AsyncMock(return_value=PropBoard(A, (matthews_points(),), FETCHED, None)),
        game_players=AsyncMock(return_value=None),
    )
    schedule = [
        ScheduledGame(A, "BOS", "TOR", START, "FUT"),
        ScheduledGame(B, "COL", "MIN", START, "FUT"),
    ]
    nhl = SimpleNamespace(schedule=AsyncMock(return_value=schedule))
    return Betting(
        db=db,
        odds=cast(Any, odds),
        nhl=cast(Any, nhl),
        config=ParlaysConfig(),
        cooldown=Cooldown(timedelta(seconds=15)),
        journal=MagicMock(),
        clock=lambda: NOW,
    )


def menu_offers():
    return offers(board().quotes) + prop_offers([matthews_points()])


def legs(*picks: tuple[int, str]):
    found = {(o.game_id, o.selection.side): o for o in offers(board().quotes)}
    return [found[pick] for pick in picks]


async def test_a_draft_is_placed_at_the_agreed_prices(betting):
    picked = legs((A, "TOR"), (B, "COL"))
    stored = []
    placement = await betting.place(
        1,
        Draft.of(picked, 10, False),
        locked(picked),
        poster=None,
        now=NOW,
        storing=lambda: stored.append(True),
    )
    parlay = placement.parlay
    assert parlay is not None and stored == [True]
    assert placement.text == f"Placed: 2-leg parlay #{parlay.id}." and placement.posted is None
    assert parlay.payout_if_won == 29  # tree.price's: 10 x 1.666 x 1.8
    kind, data = betting.journal.call_args.args[0], betting.journal.call_args.kwargs
    assert kind == "parlay_placed" and data["parlay_id"] == parlay.id and data["public"] is False


async def test_a_same_game_parlay_pays_what_the_running_cashout_said(betting):
    picked = legs((A, "TOR")) + prop_offers([matthews_points()])
    priced = price(picked, 100, same_game_factor_milli=850, max_payout=0)
    placement = await betting.place(
        1, Draft.of(picked, 100, False), locked(picked), poster=None, now=NOW
    )
    parlay = placement.parlay
    assert parlay is not None and parlay.same_game_factor_milli == 850
    assert (parlay.odds_milli, parlay.payout_if_won) == (priced.odds_milli, priced.payout)
    assert priced.payout == priced.legs[-1].cashout == 290


async def test_a_public_bet_is_posted_through_the_poster(betting, db):
    picked = legs((A, "TOR"))
    poster = AsyncMock(return_value=(77, 5))
    placement = await betting.place(
        1, Draft.of(picked, 10, True), locked(picked), poster=poster, now=NOW
    )
    parlay = placement.parlay
    assert parlay is not None and placement.posted == POSTED
    assert placement.text == f"Placed: game bet #{parlay.id}. {POST_TEXTS[POSTED]}"
    poster.assert_awaited_once_with(parlay)
    after = await store.get(db, parlay.id)
    assert after is not None and after.message is not None


@pytest.mark.parametrize(
    ("poster", "posted"),
    [
        (None, NOT_POSTED),
        (AsyncMock(return_value=None), NOT_POSTED),
        (AsyncMock(side_effect=RuntimeError("down")), NOT_POSTED),
    ],
)
async def test_a_public_bet_not_posted_is_placed_all_the_same(betting, poster, posted):
    picked = legs((A, "TOR"))
    placement = await betting.place(
        1, Draft.of(picked, 10, True), locked(picked), poster=poster, now=NOW
    )
    assert placement.parlay is not None and placement.posted == posted
    assert placement.text.endswith(POST_TEXTS[posted])


async def test_a_post_not_recorded_says_so(betting, monkeypatch):
    monkeypatch.setattr(store, "set_message", AsyncMock(side_effect=RuntimeError("locked")))
    picked = legs((A, "TOR"))
    placement = await betting.place(
        1,
        Draft.of(picked, 10, True),
        locked(picked),
        poster=AsyncMock(return_value=(7, 8)),
        now=NOW,
    )
    assert placement.parlay is not None and placement.posted == UNRECORDED


async def test_a_moved_price_places_nothing_and_gives_the_cooldown_back(betting, db):
    picked = legs((A, "TOR"))
    betting.odds.fresh_quotes.return_value = board(tor_odds=1600)
    stored = []
    placement = await betting.place(
        1,
        Draft.of(picked, 10, False),
        locked(picked),
        poster=None,
        now=NOW,
        storing=lambda: stored.append(True),
    )
    assert (placement.parlay, placement.text, stored) == (None, ODDS_MOVED, [])
    assert placement.repriced is not None and placement.repriced.legs[0].odds_milli == 1600
    again = await betting.place(
        1, Draft.of(picked, 10, False), locked(placement.repriced.legs), poster=None, now=NOW
    )
    assert again.parlay is not None and again.parlay.legs[0].leg.odds_milli == 1600


async def test_placing_again_at_once_waits_for_the_shared_cooldown(betting):
    picked = legs((A, "TOR"))
    draft = Draft.of(picked, 10, False)
    assert (await betting.place(1, draft, locked(picked), poster=None, now=NOW)).parlay
    second = await betting.place(1, draft, locked(picked), poster=None, now=NOW)
    assert second.parlay is None and second.text.startswith("Slow down")


async def test_a_leg_off_the_offer_is_gone(betting):
    gone = Draft((f"{A}:ml:NYR:",), 10, False)
    placement = await betting.place(
        1, gone, [(A, Selection(MONEYLINE, "NYR"), 2000)], poster=None, now=NOW
    )
    assert placement.parlay is None and placement.gone == {0: GONE_OFF_OFFER}
    assert placement.text.startswith("Not placed: Leg 1 isn't on offer any more")


STARTED = "Not placed: BOS @ TOR has already started: bets close at puck drop."


@pytest.mark.parametrize(
    "nhl_game",
    [
        ScheduledGame(A, "BOS", "TOR", START, "LIVE"),  # dropped before its listed start
        ScheduledGame(A, "BOS", "TOR", NOW - timedelta(seconds=1), "FUT"),  # earlier than the odds'
        ScheduledGame(A, "BOS", "TOR", NOW, "FUT"),  # puck drop is now
        None,  # missing from the NHL's schedule
    ],
    ids=["live", "nhl_start_earlier", "nhl_start_now", "not_scheduled"],
)
async def test_a_leg_whose_game_the_nhl_has_started_places_nothing(betting, db, nhl_game):
    others = [g for g in betting.nhl.schedule.return_value if g.id != A]
    betting.nhl.schedule.return_value = others + ([nhl_game] if nhl_game else [])
    picked = legs((A, "TOR"), (B, "COL"))
    stored = []
    placement = await betting.place(
        1,
        Draft.of(picked, 10, False),
        locked(picked),
        poster=None,
        now=NOW,
        storing=lambda: stored.append(True),
    )
    assert (placement.parlay, placement.gone, stored) == (None, {0: GONE_STARTED}, [])
    assert placement.text == STARTED
    assert await store.open_for(db, 1) == []
    assert (await stocks.account(db, 1)).cash == market.STARTING
    rest = legs((B, "COL"))  # the cooldown given back: the rest places at once
    again = await betting.place(1, Draft.of(rest, 10, False), locked(rest), poster=None, now=NOW)
    assert again.parlay is not None


async def test_a_game_that_starts_while_placing_places_nothing(betting, db):
    """Placing reads its clock again once the odds and the NHL's schedule are
    refreshed: puck drop (the NHL's start) passed meanwhile, nothing is stored."""
    betting = replace(betting, clock=lambda: START)
    picked = legs((A, "TOR"), (B, "COL"))
    stored = []
    claim = AsyncMock(return_value=True)
    placement = await betting.place(
        1,
        Draft.of(picked, 10, False),
        locked(picked),
        poster=None,
        now=NOW,
        storing=lambda: stored.append(True),
        claim=claim,
    )
    assert placement.parlay is None and placement.gone == {0: GONE_STARTED, 1: GONE_STARTED}
    assert placement.text == STARTED and stored == []
    claim.assert_not_awaited()
    assert await store.open_for(db, 1) == []
    betting.journal.assert_not_called()
    assert betting.cooldown.wait(1, NOW) is None  # given back


async def test_a_bet_is_placed_at_the_clock_read_before_storing_it(betting):
    stored_at = NOW + timedelta(seconds=20)  # the odds and the schedule took 20 s
    betting = replace(betting, clock=lambda: stored_at)
    picked = legs((A, "TOR"))
    placement = await betting.place(
        1, Draft.of(picked, 10, False), locked(picked), poster=None, now=NOW
    )
    assert placement.parlay is not None and placement.parlay.placed_at == stored_at


async def test_a_rule_refuses_and_gives_the_cooldown_back(betting):
    picked = legs((A, "TOR"))
    refused = await betting.place(
        1, Draft.of(picked, 10**9, False), locked(picked), poster=None, now=NOW
    )
    assert refused.parlay is None and refused.text.startswith("Not placed: You have")
    placed = await betting.place(
        1, Draft.of(picked, 10, False), locked(picked), poster=None, now=NOW
    )
    assert placed.parlay is not None


async def test_placing_needs_a_finished_onboarding(betting):
    picked = legs((A, "TOR"))
    placement = await betting.place(
        2, Draft.of(picked, 10, False), locked(picked), poster=None, now=NOW
    )
    assert placement.parlay is None and placement.text.startswith("Finish onboarding")


async def test_a_claim_refused_stores_nothing_and_gives_the_cooldown_back(betting, db):
    picked = legs((A, "TOR"))
    draft = Draft.of(picked, 10, False)
    claimed: list[int] = []

    async def refuse(parlay_id: int) -> bool:
        claimed.append(parlay_id)
        return False

    placement = await betting.place(1, draft, locked(picked), poster=None, now=NOW, claim=refuse)
    assert placement.parlay is None and placement.taken and placement.text == SLIP_TAKEN
    assert len(claimed) == 1 and await store.get(db, claimed[0]) is None  # rolled back
    assert await store.open_for(db, 1) == []
    assert (await stocks.account(db, 1)).cash == market.STARTING
    betting.journal.assert_not_called()
    again = await betting.place(1, draft, locked(picked), poster=None, now=NOW)
    assert again.parlay is not None  # the cooldown given back


@pytest.mark.parametrize("shared_cooldown", [True, False])
async def test_one_link_draft_placed_from_two_sides_at_once_is_one_bet(
    betting, db, shared_cooldown
):
    """The panel and the page placing the same version of a link's draft:
    the shared cooldown refuses the second; without it, the link's claim does."""
    picked = legs((A, "TOR"))
    draft = Draft.of(picked, 10, False)
    token = await links.create(db, 1, NOW, 24, draft)
    sides = [
        betting,
        betting if shared_cooldown else replace(betting, cooldown=Cooldown(timedelta(0))),
    ]
    placements = await asyncio.gather(
        *(
            side.place(
                1,
                draft,
                locked(picked),
                poster=None,
                now=NOW,
                claim=links.claim(db, token, 1, links.NEW_VERSION, NOW),
            )
            for side in sides
        )
    )
    [placed] = await store.open_for(db, 1)
    assert [p.parlay.id for p in placements if p.parlay is not None] == [placed.id]
    assert (await stocks.account(db, 1)).cash == market.STARTING - 10
    link = await links.lookup(db, token, NOW)
    assert link is not None and link.parlay_id == placed.id
    [refused] = [p for p in placements if p.parlay is None]
    assert refused.taken is not shared_cooldown


async def test_a_draft_without_a_stake_isnt_placed(betting):
    with pytest.raises(ValueError):
        await betting.place(2, Draft(), (), poster=None, now=NOW)


async def test_the_menus_list_the_games_and_the_props_fetched(betting):
    offered, problem = await betting.panel_offers(NOW)
    assert offered == menu_offers() and problem is None
    found, teams, problem = await betting.game_props(A, NOW)
    assert found == prop_offers([matthews_points()]) and teams == {} and problem is None


@pytest.mark.parametrize(
    "nhl_game",
    [
        ScheduledGame(A, "BOS", "TOR", START, "LIVE"),
        ScheduledGame(A, "BOS", "TOR", NOW - timedelta(seconds=1), "FUT"),
        ScheduledGame(A, "BOS", "TOR", NOW, "PRE"),
    ],
    ids=["live", "nhl_start_earlier", "nhl_start_now"],
)
async def test_the_menus_leave_out_a_game_the_nhl_has_started(betting, nhl_game):
    betting.nhl.schedule.return_value[0] = nhl_game
    assert await betting.nhl_started(menu_offers(), NOW) == {A}
    offered, _ = await betting.panel_offers(NOW)
    assert offered == [o for o in menu_offers() if o.game_id == B]


async def test_the_menus_keep_the_odds_starts_when_the_nhl_cant_say(betting):
    """A game the NHL doesn't list stays (placing refuses it), and so does
    every game while the NHL is unreachable (placing refuses then too)."""
    betting.nhl.schedule.return_value = betting.nhl.schedule.return_value[1:]
    assert await betting.nhl_started(menu_offers(), NOW) == set()
    betting.nhl.schedule.side_effect = httpx.ConnectError("down")
    offered, _ = await betting.panel_offers(NOW)
    assert offered == menu_offers()


async def test_no_offers_ask_the_nhl_nothing(betting):
    assert await betting.nhl_started([], NOW) == set()
    betting.nhl.schedule.assert_not_awaited()
