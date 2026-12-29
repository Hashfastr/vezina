"""A bet slip's rules on its legs alone, as plain data (pure: no Discord or
database I/O). The /bet panel (vezina.parlays.slip BetSlip, its menus) and
the bet page (vezina-ojs) both follow them, so the page adds no betting rule
of its own.

- The kind follows from the legs (vezina-l09, `kind`): one leg is a game bet
  or a player bet, legs on different games a parlay (one leg per game), 2 legs
  or more on one game a same game parlay (`same_game_id`, vezina-nna), whose
  odds are trimmed by [parlays] same_game_factor (`same_game_factor`).
- One more leg (`fits`): any game on an empty slip; on a one-leg slip another
  game (making a parlay) or more bets on its game (making a same game
  parlay); a parlay's on a game it has no leg on; a same game parlay's on its
  game. A leg on the slip's game clashes with none of its legs
  (rules.same_game_clash: one game bet, one bet per player). Never past
  max_legs. `adds` says which of the two ways is open (more bets on the
  slip's game are player bets: open while props are offered at all),
  `leg_games` lists the games one more leg may be on, `leg_offers` its bets
  on one of them and `bet_types` their bet types.
- `draft_legs`: a draft's legs as on offer now, and those a placing refuses
  and why, in the panel's words: off the offer (moved, `GONE_OFF_OFFER`),
  their game started (`GONE_STARTED`) or clashing with the legs before them
  (the words of rules.slip_error); `kept` the others.
- `price`: the slip's price leg by leg: each leg's odds and the running
  cashout up to it (what the legs so far pay at the stake, a same game
  parlay's trimmed as placing it with that many legs would: rules.payout),
  the total odds and what a win pays; `price_draft` all of that for a draft
  (draft.Draft, the slip's lasting state) from the odds of the moment.
- `locked`: what a member agrees to place; placing (vezina.parlays.placing)
  refuses legs whose price moved since.

Legs are Offers (being built) or Legs (priced to place): both carry the game,
the pick and its price.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from vezina.parlays.draft import Draft
from vezina.parlays.offers import Offer, find, game_firsts
from vezina.parlays.rules import (
    MONEYLINE,
    PUCKLINE,
    TOTAL,
    Leg,
    Selection,
    combined_odds,
    payout,
    repeat_error,
    same_game_clash,
    slip_kind,
)

PROPS = "props"  # the bet type of player props
# bet type -> its name, in menu order (no descriptions: members know what a
# winner is, vezina-8jl and vezina-8qh)
KINDS = {
    MONEYLINE: "Winner",
    PUCKLINE: "Puck line",
    TOTAL: "Total goals",
    PROPS: "Player bets",
}
# why placing found a leg gone for good (`refusals`, placing.Prepared.gone):
# the panel takes it off
GONE_OFF_OFFER = (
    "it isn't on offer any more (its game started, its line moved or its odds are "
    "too old); pick it again."
)
GONE_STARTED = "its game has started (bets close at puck drop)."


def taken(legs: Iterable[Offer | Leg]) -> set[int]:
    """The games with a leg on the slip."""
    return {leg.game_id for leg in legs}


def same_game_id(legs: Sequence[Offer | Leg]) -> int | None:
    """The game of a same game parlay (2 legs or more, all on one game), or
    None: the legs aren't one."""
    return legs[0].game_id if len(legs) > 1 and len(taken(legs)) == 1 else None


def same_game_factor(legs: Sequence[Offer | Leg], same_game_factor_milli: int) -> int | None:
    """The factor the legs' odds are trimmed by ([parlays] same_game_factor
    in thousandths): a same game parlay's, else None."""
    return same_game_factor_milli if same_game_id(legs) is not None else None


def kind(legs: Sequence[Offer | Leg]) -> str:
    """ "Game bet", "Player bet", "Same game parlay" or "N-leg parlay" (legs
    there are)."""
    return slip_kind([leg.selection for leg in legs], same_game_id(legs) is not None)


def locked(legs: Iterable[Leg | Offer]) -> tuple[tuple[int, Selection, int], ...]:
    """What a member agrees to place: each leg's game, pick (line included)
    and price."""
    return tuple((leg.game_id, leg.selection, leg.odds_milli) for leg in legs)


# ---- one more leg -------------------------------------------------------------


def addable(legs: Sequence[Offer | Leg], offered: Iterable[Offer], game_id: int) -> list[Offer]:
    """Of `offered`, what a leg on `game_id` may be beside `legs` when it
    joins them on one game: on it, clashing with none of them
    (rules.same_game_clash)."""
    picked = [leg.selection for leg in legs]
    return [
        o for o in offered if o.game_id == game_id and same_game_clash(picked, o.selection) is None
    ]


def bet_types(offered: Iterable[Offer], game_id: int, props_offered: bool) -> list[str]:
    """The game's bet types (KINDS' keys, in order): the game markets it has
    offers in, and PROPS when player props are offered at all (a game's are
    fetched when picked)."""
    markets = {o.selection.market for o in offered if o.game_id == game_id}
    found = [market for market in (MONEYLINE, PUCKLINE, TOTAL) if market in markets]
    return [*found, PROPS] if props_offered else found


def other_games(legs: Sequence[Offer | Leg], offered: Iterable[Offer]) -> list[int]:
    """The games on offer that have no leg on the slip, the earliest first."""
    games = taken(legs)
    return [game_id for game_id in game_firsts(offered) if game_id not in games]


def branches(
    legs: Sequence[Offer | Leg], offered: Sequence[Offer], props_offered: bool
) -> tuple[bool, bool]:
    """A one-leg slip's ways to add a leg: whether another game is on offer
    (making a parlay), and whether player bets are offered at all (more bets
    on its game, making a same game parlay, are player bets: a game's props
    are fetched when picked)."""
    return bool(other_games(legs, offered)), props_offered


def adds(
    legs: Sequence[Offer | Leg], offered: Sequence[Offer], *, max_legs: int, props_offered: bool
) -> tuple[bool, bool]:
    """What one more leg can be now: on another game (an empty slip's first,
    a one-leg slip's or a parlay's next), and player bets on the slip's game
    (a one-leg slip's or a same game parlay's: `branches`); neither on a full
    slip."""
    if len(legs) >= max_legs:
        return False, False
    if same_game_id(legs) is not None:
        return False, props_offered
    if len(legs) == 1:
        return branches(legs, offered, props_offered)
    return bool(other_games(legs, offered)), False


def fits(legs: Sequence[Offer | Leg], offer: Offer, max_legs: int) -> bool:
    """Whether `offer` can join `legs` as one more leg (see the module)."""
    if len(legs) >= max_legs:
        return False
    game_id = same_game_id(legs)
    if game_id is None and len(legs) != 1:  # an empty slip or a parlay
        return offer.game_id not in taken(legs)
    if offer.game_id == legs[0].game_id:  # more bets on the slip's game
        return bool(addable(legs, [offer], offer.game_id))
    return game_id is None  # a one-leg slip's other game: a parlay


def leg_games(
    legs: Sequence[Offer | Leg], offered: Sequence[Offer], *, max_legs: int, props_offered: bool
) -> set[int]:
    """The games one more leg may be on (`adds`)."""
    other_game, same_game = adds(legs, offered, max_legs=max_legs, props_offered=props_offered)
    games = set(other_games(legs, offered)) if other_game else set()
    if same_game:
        games.add(legs[0].game_id)
    return games


def leg_offers(
    legs: Sequence[Offer | Leg], offered: Iterable[Offer], game_id: int, max_legs: int
) -> list[Offer]:
    """Of `offered`, the bets one more leg on `game_id` may be (`fits`)."""
    return [o for o in offered if o.game_id == game_id and fits(legs, o, max_legs)]


def draft_legs(
    draft: Draft, offered: Sequence[Offer], now: datetime
) -> tuple[list[Offer | None], dict[int, str]]:
    """The draft's legs, in order, as on offer now (None: not on offer, or an
    unreadable key), and those a placing refuses, {index: why}
    (member-facing): not on offer any more (`GONE_OFF_OFFER`), their game
    started (`GONE_STARTED`), or clashing with a leg before them, as
    rules.slip_error says it: a same game parlay's clash
    (rules.same_game_clash), else a second leg on a game
    (rules.repeat_error)."""
    found = [None if pick is None else find(offered, *pick) for pick in draft.picks()]
    refused: dict[int, str] = {}
    kept: list[tuple[int, Offer]] = []
    for n, offer in enumerate(found):
        if offer is None:
            refused[n] = GONE_OFF_OFFER
        elif offer.start <= now:
            refused[n] = GONE_STARTED
        else:
            kept.append((n, offer))
    legs = [offer for _, offer in kept]
    same_game = same_game_id(legs) is not None
    firsts: dict[int, Selection] = {}  # each game's first pick
    for i, (n, offer) in enumerate(kept):
        clash = None
        if same_game:
            clash = same_game_clash((leg.selection for leg in legs[:i]), offer.selection)
        elif offer.game_id in firsts:
            clash = repeat_error(offer.leg(offer.start), firsts[offer.game_id])
        firsts.setdefault(offer.game_id, offer.selection)
        if clash is not None:
            refused[n] = clash
    return found, dict(sorted(refused.items()))


def kept(found: Sequence[Offer | None], refused: Iterable[int]) -> list[Offer]:
    """The legs `draft_legs` found that a placing doesn't refuse, in order:
    what the slip's price and its next leg go by."""
    return [offer for n, offer in enumerate(found) if offer is not None and n not in refused]


# ---- the price ----------------------------------------------------------------


@dataclass(frozen=True)
class LegPrice:
    """One leg of a priced slip, and the slip up to it."""

    odds_milli: int  # the leg's own odds
    cashout: int | None  # what they pay at the stake (rules.payout); None without one


@dataclass(frozen=True)
class Pricing:
    """A slip's price (`price`)."""

    kind: str | None  # `kind`; None without legs
    legs: tuple[LegPrice, ...]
    same_game_factor_milli: int | None  # a same game parlay's trim, else None
    odds_milli: int  # all the legs combined, trimmed (1000 without legs)
    payout: int | None  # what a win pays at the stake; None without a stake or legs


def slip_odds(legs: Sequence[Offer | Leg], same_game_factor_milli: int) -> int:
    """The legs' odds multiplied, a same game parlay's trimmed by
    `same_game_factor_milli` once per leg beyond the first (odds_milli,
    rounded down: rules.combined_odds)."""
    factor = same_game_factor(legs, same_game_factor_milli)
    return combined_odds((leg.odds_milli for leg in legs), factor)


def price(
    legs: Sequence[Offer | Leg],
    stake: int | None,
    *,
    same_game_factor_milli: int,
    max_payout: int,
) -> Pricing:
    """The slip's price leg by leg ([parlays] same_game_factor in thousandths,
    max_payout: 0 = none): leg n's running cashout is what its first n legs
    pay at `stake`, a same game parlay's trimmed for n legs, exactly as
    placing (store.place: rules.payout) prices a slip of those legs; the last
    is what a win pays."""
    factor = same_game_factor(legs, same_game_factor_milli)
    odds = [leg.odds_milli for leg in legs]
    priced = tuple(
        LegPrice(
            odds_milli=leg_odds,
            cashout=None if stake is None else payout(stake, odds[:n], max_payout, factor),
        )
        for n, leg_odds in enumerate(odds, 1)
    )
    return Pricing(
        kind=kind(legs) if legs else None,
        legs=priced,
        same_game_factor_milli=factor,
        odds_milli=combined_odds(odds, factor),
        payout=priced[-1].cashout if priced else None,
    )


@dataclass(frozen=True)
class DraftPrice:
    """A draft priced from the odds of the moment (`price_draft`)."""

    offers: tuple[Offer | None, ...]  # each leg as on offer now; None: it isn't
    refusals: dict[int, str]  # the legs a placing refuses, {index: why} (`draft_legs`)
    pricing: Pricing  # the other legs, in order, at the draft's stake


def price_draft(
    draft: Draft,
    offered: Sequence[Offer],
    *,
    now: datetime,
    same_game_factor_milli: int,
    max_payout: int,
) -> DraftPrice:
    """The draft's legs as on offer now, the refused ones and the price of
    the rest (`price`), as placing would price them now."""
    found, refused = draft_legs(draft, offered, now)
    pricing = price(
        kept(found, refused),
        draft.stake,
        same_game_factor_milli=same_game_factor_milli,
        max_payout=max_payout,
    )
    return DraftPrice(tuple(found), refused, pricing)
