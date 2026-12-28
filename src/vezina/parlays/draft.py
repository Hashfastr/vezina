"""A bet slip's lasting state as one plain value (pure): `Draft`, its legs
as offer keys (vezina.parlays.offers offer_key), the stake and who sees the
bet. Nothing else: no price (placing prices the legs again from the odds of
the moment) and nothing of a front end's own (the /bet panel's open menu and
notes stay in slip.BetSlip, the page's in the browser).

It is what a bet link keeps (vezina.web.links, bet_links.slip as
`to_json`), what slip.BetSlip.draft() makes of the panel's slip, and what
placing places (vezina.parlays.placing Betting.place); tree.price_draft
prices it, tree.draft_legs reads its legs back from what is on offer.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass

from vezina.parlays.offers import Offer, offer_key, parse_key
from vezina.parlays.rules import Leg, Selection


@dataclass(frozen=True)
class Draft:
    """A slip: its legs as offer keys, in order, the stake (None: not set
    yet) and whether the bet is to be posted publicly."""

    legs: tuple[str, ...] = ()
    stake: int | None = None
    public: bool = False

    @classmethod
    def of(cls, legs: Iterable[Offer | Leg], stake: int | None, public: bool) -> Draft:
        """The draft of a slip of these legs."""
        keys = tuple(offer_key(leg.game_id, leg.selection) for leg in legs)
        return cls(keys, stake, public)

    def picks(self) -> list[tuple[int, Selection] | None]:
        """Each leg's (game, pick), None for a key that isn't one (parse_key)."""
        return [parse_key(key) for key in self.legs]

    def to_json(self) -> str:
        return json.dumps({"legs": list(self.legs), "stake": self.stake, "public": self.public})

    @classmethod
    def from_json(cls, text: str) -> Draft:
        data = json.loads(text)
        return cls(tuple(data["legs"]), data["stake"], bool(data["public"]))
