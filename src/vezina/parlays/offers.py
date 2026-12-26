"""What a member can bet on: the cached odds (vezina.odds) as offers (pure).

One offer per game, market and side: the line and price of the quote the
odds service picked (one source per game and market, one bookmaker per
market). /parlay place's leg options are autocompleted with them: the
choice's value is a compact key (`offer_key`: "game_id:market:side:point")
that the command decodes (`parse_key`) and looks up again in the odds of the
moment (`find`), never trusting the price or the line the member saw.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from vezina.nhl.teams import BY_ABBREV
from vezina.odds.cache import Quote
from vezina.parlays.rules import (
    MARKETS,
    MONEYLINE,
    OVER,
    PUCKLINE,
    TOTAL,
    UNDER,
    Leg,
    Selection,
)
from vezina.parlays.view import odds_text, pick_text

EASTERN = ZoneInfo("America/New_York")  # NHL fans read start times in Eastern time
CHOICE_MAX = 100  # Discord's limit on a choice's name and value
# market <-> its code in an offer key
CODES = {MONEYLINE: "ml", PUCKLINE: "pl", TOTAL: "tot"}
MARKET_OF_CODE = {code: market for market, code in CODES.items()}
# words a member may type to find a market's offers
MARKET_WORDS = {MONEYLINE: "moneyline ml", PUCKLINE: "puck line puckline pl spread", TOTAL: "total"}


@dataclass(frozen=True)
class Offer:
    game_id: int
    away: str  # team abbrevs
    home: str
    start: datetime  # the provider's start time
    selection: Selection
    odds_milli: int
    bookmaker: str
    priced_at: datetime  # when the price was fetched
    provider: str
    event_id: str

    def leg(self, start: datetime) -> Leg:
        """The offer as a leg starting at `start`, the NHL's start time (it
        drives settlement's void timer; a provider's may be hours off). Bets
        still close at the earlier of the two: the odds cache offers only
        events whose provider start is ahead."""
        return Leg(
            game_id=self.game_id,
            away=self.away,
            home=self.home,
            start=start,
            selection=self.selection,
            odds_milli=self.odds_milli,
            bookmaker=self.bookmaker,
            priced_at=self.priced_at,
            provider=self.provider,
            event_id=self.event_id,
        )


def offers(quotes: Iterable[Quote]) -> list[Offer]:
    """One offer per game, market and side (the first quote of each, as the
    cache orders them: by start, market, side and bookmaker)."""
    found: dict[tuple[int, str, str], Offer] = {}
    for q in quotes:
        game_id, price = q.event.nhl_game_id, q.price
        if game_id is None or price.market not in MARKETS:
            continue
        key = (game_id, price.market, price.outcome)
        if key in found:
            continue
        found[key] = Offer(
            game_id=game_id,
            away=q.event.away,
            home=q.event.home,
            start=q.event.commence_time,
            selection=Selection(
                price.market, price.outcome, None if price.market == MONEYLINE else price.point
            ),
            odds_milli=price.odds_milli,
            bookmaker=price.bookmaker,
            priced_at=q.fetched_at,
            provider=q.event.provider,
            event_id=q.event.event_id,
        )
    return list(found.values())


# ---- keys -------------------------------------------------------------------


def offer_key(game_id: int, selection: Selection) -> str:
    """ "2026020500:pl:TOR:-1.5"; a moneyline has no point: "2026020500:ml:TOR:"."""
    point = "" if selection.point is None else f"{selection.point:g}"
    return f"{game_id}:{CODES[selection.market]}:{selection.side}:{point}"


def parse_key(text: str) -> tuple[int, Selection] | None:
    """(game id, pick) of an `offer_key`, or None when `text` isn't one."""
    parts = text.strip().split(":")
    if len(parts) != 4 or len(text) > CHOICE_MAX:
        return None
    game, code, side, point = parts
    market = MARKET_OF_CODE.get(code)
    # isdigit() alone passes Unicode digits ("²") that int() refuses
    if market is None or not (game.isascii() and game.isdigit()) or not side:
        return None
    if market == MONEYLINE:
        return (int(game), Selection(market, side)) if not point else None
    if market == TOTAL and side not in (OVER, UNDER):
        return None
    try:
        line = float(point)
    except ValueError:
        return None
    if line != line or abs(line) > 100:  # NaN or absurd
        return None
    return int(game), Selection(market, side, line)


def find(offered: Sequence[Offer], game_id: int, selection: Selection) -> Offer | None:
    """The offer for exactly this pick (same game, market, side and line)."""
    for offer in offered:
        if offer.game_id == game_id and offer.selection == selection:
            return offer
    return None


# ---- display ----------------------------------------------------------------


def start_text(start: datetime) -> str:
    """'Sat 7:00 PM ET'."""
    when = start.astimezone(EASTERN)
    return f"{when:%a} {when.strftime('%I:%M %p').lstrip('0')} ET"


def choice_name(offer: Offer) -> str:
    """'BOS @ TOR Sat 7:00 PM ET · TOR moneyline -154 (1.65)', at most CHOICE_MAX."""
    name = (
        f"{offer.away} @ {offer.home} {start_text(offer.start)} · "
        f"{pick_text(offer.selection)} {odds_text(offer.odds_milli)}"
    )
    return name[:CHOICE_MAX]


def _haystack(offer: Offer) -> str:
    teams = [BY_ABBREV.get(offer.away), BY_ABBREV.get(offer.home)]
    names = " ".join(t.name for t in teams if t)
    sel = offer.selection
    return " ".join(
        (
            offer.away,
            offer.home,
            f"{offer.away}@{offer.home}",
            names,
            sel.side,
            pick_text(sel),
            MARKET_WORDS[sel.market],
        )
    ).lower()


def matches(offer: Offer, text: str) -> bool:
    """Every word typed appears in the offer's teams (abbrevs or names) or pick."""
    hay = _haystack(offer)
    return all(word in hay for word in text.lower().split())


def choices(offered: Iterable[Offer], text: str, limit: int) -> list[tuple[str, str]]:
    """(name, key) of the offers matching `text`, soonest game first, at most `limit`."""
    hits = sorted(
        (o for o in offered if matches(o, text)),
        key=lambda o: (o.start, o.game_id, MARKETS.index(o.selection.market), o.selection.side),
    )
    return [(choice_name(o), offer_key(o.game_id, o.selection)) for o in hits[:limit]]


def _side_order(offer: Offer) -> int:
    """Away before home, over before under."""
    order = {offer.away: 0, offer.home: 1, OVER: 0, UNDER: 1}
    return order.get(offer.selection.side, 2)


def _short_pick(selection: Selection) -> str:
    """A pick within its market's line: "TOR", "TOR -1.5", "Over 6.5"."""
    if selection.market == MONEYLINE or selection.point is None:
        return selection.side
    if selection.market == PUCKLINE:
        return f"{selection.side} {selection.point:+g}"
    return f"{'Over' if selection.side == OVER else 'Under'} {selection.point:g}"


def game_lines(offered: Sequence[Offer]) -> list[str]:
    """One game's markets, a line each: "Moneyline: BOS +130 (2.30) · TOR -150 (1.666)"."""
    lines = []
    for market, label in ((MONEYLINE, "Moneyline"), (PUCKLINE, "Puck line"), (TOTAL, "Total")):
        picks = sorted((o for o in offered if o.selection.market == market), key=_side_order)
        if picks:
            text = " · ".join(
                f"{_short_pick(o.selection)} {odds_text(o.odds_milli)}" for o in picks
            )
            lines.append(f"{label}: {text}")
    return lines
