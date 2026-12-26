"""What a member can bet on: the cached odds (vezina.odds) as offers (pure).

One offer per game, market and side: the line and price of the quote the
odds service picked (one source per game and market, one bookmaker per
market). /parlay place's leg options are autocompleted with them: the
choice's value is a compact key (`offer_key`: "game_id:market:side:point")
that the command decodes (`parse_key`) and looks up again in the odds of the
moment (`find`), never trusting the price or the line the member saw.

Player props (vezina-bra, `prop_offers`): one offer per game, market,
player, side and point, keyed "game_id:market:player_id:side:point". The
autocomplete lists a prop only when what is typed names it (its player, or a
prop word like "points" or "saves"): a team alone lists its game's markets.
`prop_fields` lays one game's props out for /parlay props.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from vezina.contracts.players import normalize
from vezina.nhl.teams import BY_ABBREV
from vezina.odds.cache import PropQuote, Quote
from vezina.parlays.rules import (
    ANYTIME_GOAL,
    ASSISTS,
    BLOCKS,
    FIRST_GOAL,
    GOALS,
    LAST_GOAL,
    MARKETS,
    MONEYLINE,
    NO,
    OVER,
    POINTS,
    PP_POINTS,
    PROP_MARKETS,
    PUCKLINE,
    SAVES,
    SHOTS,
    STAT_MARKETS,
    TOTAL,
    UNDER,
    YES,
    Leg,
    Selection,
    prop_point_ok,
)
from vezina.parlays.view import STAT_NAMES, odds_text, pick_text
from vezina.services.text import EMBED_FIELD_MAX

EASTERN = ZoneInfo("America/New_York")  # NHL fans read start times in Eastern time
CHOICE_MAX = 100  # Discord's limit on a choice's name and value
# market <-> its code in an offer key
CODES = {
    MONEYLINE: "ml",
    PUCKLINE: "pl",
    TOTAL: "tot",
    GOALS: "g",
    ASSISTS: "a",
    POINTS: "pts",
    SHOTS: "sog",
    BLOCKS: "blk",
    PP_POINTS: "ppp",
    SAVES: "sv",
    ANYTIME_GOAL: "ags",
    FIRST_GOAL: "fgs",
    LAST_GOAL: "lgs",
}
MARKET_OF_CODE = {code: market for market, code in CODES.items()}
# words a member may type to find a market's offers
MARKET_WORDS = {
    MONEYLINE: "moneyline ml",
    PUCKLINE: "puck line puckline pl spread",
    TOTAL: "total",
    GOALS: "goals player props",
    ASSISTS: "assists player props",
    POINTS: "points pts player props",
    SHOTS: "shots on goal sog player props",
    BLOCKS: "blocked shots blocks player props",
    PP_POINTS: "power play points powerplay ppp player props",
    SAVES: "saves goalie player props",
    ANYTIME_GOAL: "anytime goal scorer goalscorer scores player props",
    FIRST_GOAL: "first goal scorer goalscorer scores player props",
    LAST_GOAL: "last goal scorer goalscorer scores player props",
}
# the prop markets as they are listed (autocomplete, /parlay props): the most bet first
PROP_ORDER = (
    ANYTIME_GOAL,
    POINTS,
    GOALS,
    ASSISTS,
    SHOTS,
    SAVES,
    BLOCKS,
    PP_POINTS,
    FIRST_GOAL,
    LAST_GOAL,
)
# a prop market's title on the /parlay props board
PROP_TITLES = {
    ANYTIME_GOAL: "Anytime goal",
    FIRST_GOAL: "First goal",
    LAST_GOAL: "Last goal",
    **{market: name.capitalize() for market, name in STAT_NAMES.items()},
}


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


def prop_offers(quotes: Iterable[PropQuote]) -> list[Offer]:
    """One offer per game, market, player, side and point (the first quote of
    each, as the cache orders them)."""
    found: dict[tuple[int, str, int, str, float | None], Offer] = {}
    for q in quotes:
        game_id, prop = q.event.nhl_game_id, q.prop
        if game_id is None or prop.market not in PROP_MARKETS:
            continue
        key = (game_id, prop.market, prop.player_id, prop.outcome, prop.point)
        if key in found:
            continue
        found[key] = Offer(
            game_id=game_id,
            away=q.event.away,
            home=q.event.home,
            start=q.event.commence_time,
            selection=Selection(prop.market, prop.outcome, prop.point, prop.player_id, prop.player),
            odds_milli=prop.odds_milli,
            bookmaker=prop.bookmaker,
            priced_at=q.fetched_at,
            provider=q.event.provider,
            event_id=q.event.event_id,
        )
    return list(found.values())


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
    """ "2026020500:pl:TOR:-1.5"; a moneyline has no point: "2026020500:ml:TOR:";
    a player prop names its player: "2026020500:pts:8479318:over:1.5"."""
    point = "" if selection.point is None else f"{selection.point:g}"
    code = CODES[selection.market]
    if selection.is_prop:
        return f"{game_id}:{code}:{selection.player_id}:{selection.side}:{point}"
    return f"{game_id}:{code}:{selection.side}:{point}"


def _number(text: str) -> bool:
    # isdigit() alone passes Unicode digits ("²") that int() refuses
    return text.isascii() and text.isdigit()


def _parse_prop_key(parts: Sequence[str]) -> tuple[int, Selection] | None:
    """(game id, pick) of a player prop's `offer_key` parts, or None."""
    game, code, player, side, point = parts
    market = MARKET_OF_CODE.get(code)
    if market not in PROP_MARKETS or not (_number(game) and _number(player)):
        return None
    if market not in STAT_MARKETS:
        ok = side in (YES, NO) and not point
        return (int(game), Selection(market, side, None, int(player))) if ok else None
    try:
        line = float(point)
    except ValueError:
        return None
    if side not in (OVER, UNDER) or not prop_point_ok(line):
        return None
    return int(game), Selection(market, side, line, int(player))


def parse_key(text: str) -> tuple[int, Selection] | None:
    """(game id, pick) of an `offer_key`, or None when `text` isn't one."""
    parts = text.strip().split(":")
    if len(text) > CHOICE_MAX:
        return None
    if len(parts) == 5:
        return _parse_prop_key(parts)
    if len(parts) != 4:
        return None
    game, code, side, point = parts
    market = MARKET_OF_CODE.get(code)
    if market not in MARKETS or not _number(game) or not side:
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


def _prop_words(offer: Offer) -> tuple[list[str], list[str]]:
    """A prop's own words (its player's name, market and line) and its game's
    (teams, side), normalized like what is typed (accents and dots dropped)."""
    sel = offer.selection
    point = f"{sel.point:g}" if sel.point is not None else ""
    own = normalize(f"{sel.player} {MARKET_WORDS[sel.market]} {point}").split()
    teams = [BY_ABBREV.get(offer.away), BY_ABBREV.get(offer.home)]
    names = " ".join(t.name for t in teams if t)
    return own, normalize(f"{offer.away} {offer.home} {names} {sel.side}").split()


def prop_matches(offer: Offer, text: str) -> bool:
    """Every word typed starts a word of the prop (player, market, line, side)
    or of its game's teams, and one names the prop itself (its player or
    market): a team alone lists its game's markets, not its many props."""
    typed = normalize(text).split()
    own, game = _prop_words(offer)
    every = own + game
    return (
        bool(typed)
        and all(any(w.startswith(t) for w in every) for t in typed)
        and any(any(w.startswith(t) for w in own) for t in typed)
    )


def player_matches(offer: Offer, text: str) -> bool:
    """Every word typed starts a word of the prop's player's name."""
    name = normalize(offer.selection.player).split()
    return all(any(w.startswith(t) for w in name) for t in normalize(text).split())


def _choice_order(offer: Offer) -> tuple[datetime, int, int, str, float, str]:
    """Soonest game first, then its markets in order: a game market's sides
    as before, a prop's by player, line, then over (or yes) before under."""
    sel = offer.selection
    market = (*MARKETS, *PROP_ORDER).index(sel.market)
    if not sel.is_prop:
        return offer.start, offer.game_id, market, "", 0.0, sel.side
    side = "0" if sel.side in (OVER, YES) else "1"
    return offer.start, offer.game_id, market, sel.player, sel.point or 0.0, side


def choices(offered: Iterable[Offer], text: str, limit: int) -> list[tuple[str, str]]:
    """(name, key) of the offers matching `text`, soonest game first, at most `limit`."""
    hits = sorted(
        (
            o
            for o in offered
            if (prop_matches(o, text) if o.selection.is_prop else matches(o, text))
        ),
        key=_choice_order,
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


def _prop_line(sides: Sequence[Offer]) -> str:
    """One player's line in one market, over (yes) first: "Auston Matthews
    1.5: Over -105 (1.95) · Under -115 (1.87)", "Auston Matthews: Yes +120 (2.20)"."""
    sides = sorted(sides, key=lambda o: o.selection.side not in (OVER, YES))
    first = sides[0].selection
    point = f" {first.point:g}" if first.point is not None else ""
    picks = " · ".join(f"{o.selection.side.capitalize()} {odds_text(o.odds_milli)}" for o in sides)
    return f"{first.player}{point}: {picks}"


def _fit(lines: Sequence[str], limit: int) -> str:
    """`lines` joined while they fit in `limit` characters, the rest counted
    in a last line."""
    if len("\n".join(lines)) <= limit:
        return "\n".join(lines)
    shown: list[str] = []
    for n, line in enumerate(lines):
        more = f"… {len(lines) - n} more: pick a `player`"
        if len("\n".join([*shown, line, more])) > limit:
            return "\n".join([*shown, more])
        shown.append(line)
    return "\n".join(shown)


def _likelihood(sides: Sequence[Offer]) -> tuple[int, str, float]:
    """A player's line ordered by its over (or yes) price, the most likely first."""
    backed = [o.odds_milli for o in sides if o.selection.side in (OVER, YES)]
    sel = sides[0].selection
    return min(backed or [o.odds_milli for o in sides]), sel.player, sel.point or 0.0


def prop_fields(offered: Sequence[Offer], limit: int = EMBED_FIELD_MAX) -> list[tuple[str, str]]:
    """(title, lines) of each prop market of one game's prop offers, a line
    per player and point, the most likely first (the shortest over / yes
    price); what doesn't fit in `limit` characters is counted."""
    fields = []
    for market in PROP_ORDER:
        lines: dict[tuple[int | None, float | None], list[Offer]] = {}
        for o in offered:
            if o.selection.market == market:
                lines.setdefault((o.selection.player_id, o.selection.point), []).append(o)
        if not lines:
            continue
        ordered = sorted(lines.values(), key=_likelihood)
        fields.append((PROP_TITLES[market], _fit([_prop_line(s) for s in ordered], limit)))
    return fields
