"""The bet page's JSON API under /<token>/api (vezina-ojs.4), and the page's
shell at /<token>. Thin handlers: the slip's rules, prices and placing are
vezina.parlays.tree's and the Parlays cog's Betting (vezina.parlays.placing,
shared with the /bet panel), the link's draft vezina.web.links'; the API adds
no betting rule.

Endpoints (`BetApi.add_routes`; JSON shapes in `state_json`, `games_json`,
`props_json`):

- GET /<token>: the page (vezina.web.shell) with the link's state embedded,
  as GET state answers it.
- GET /<token>/api/state: the member, the link's draft priced now (per leg its
  title, odds, the running cashout and why placing would refuse it) or the
  bet placed from it.
- GET /<token>/api/games: the games on offer and, given the draft's legs, the
  ones a next leg may be on (parlay or same game parlay), their bet types and
  sides (tree.leg_games, leg_offers).
- GET /<token>/api/games/<game id>/props: the game's player props a next leg
  may be, fetched as the panel's Player bets fetch them (Betting.game_props:
  OddsService.fresh_props, its credits and its refusal texts).
- PUT /<token>/api/draft {draft, version}: saves the draft on the version the
  page read (links.save_draft): the state priced again, or 409 with the
  link's state now (changed on Discord or in another tab, or placed).
- POST /<token>/api/place {version, public, odds}: places the link's draft at
  `version` at the odds the page showed (Betting.place, claiming the link:
  links.claim), a public bet's slip posted in #stocks-chat (Parlays
  page_poster). Nothing placed: 409 (the slip is out of date: changed, a leg
  gone, odds moved, placed elsewhere) or 422 (refused: a rule, the cash, the
  cooldown...), each with the error and the state now.

Every /<token> path answers the plain 404 page (app.not_found_page) unless the
token is a live link (links.lookup) whose owner is in the guild and not
exiled: an expired, revoked, unknown or someone's who left look alike.

Security: the token in the path is the secret (no cookies), so another site
can't make a valid request without it. A write (PUT, POST) must be
`Content-Type: application/json` (else 415) and carry PAGE_HEADER (else
403): both make a cross-site request need a CORS preflight, which is never
answered (no CORS headers at all). Bodies over MAX_BODY bytes: 413 (aiohttp's
client_max_size, set by app.make_app). Rate limits (vezina.web.limits): per
link once found, and per client IP only for the paths that find no link
(behind the reverse proxy every IP is the proxy's: scanners' requests must
not hold live links back): 429 with Retry-After. Errors are JSON
{"error": member-facing text}. Tokens are never logged: a failure logs the
link's `links.short` name.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from aiohttp import web
from aiohttp.typedefs import Handler

from vezina.exile import store as exile_store
from vezina.parlays import store, tree
from vezina.parlays.draft import Draft
from vezina.parlays.offers import PROP_TITLES, Offer, choice_order, offer_key, side_order
from vezina.parlays.placing import (
    NOT_PLACED,
    NOT_POSTED,
    ODDS_MOVED,
    POSTED,
    UNRECORDED,
    Betting,
)
from vezina.parlays.rules import (
    MILLI,
    MONEYLINE,
    OPEN,
    PUCKLINE,
    TOTAL,
    decimal_text,
    leg_count_error,
)
from vezina.parlays.slip import STAKE_MAX, bet_label, game_title, leg_title, team_name
from vezina.parlays.store import Parlay
from vezina.parlays.tree import KINDS, DraftPrice, LegPrice
from vezina.parlays.view import (
    TOO_SHORT,
    age_text,
    odds_text,
    pick_text,
    prop_pick_text,
    result_text,
    same_game_text,
)
from vezina.services.cogs import loaded_cog
from vezina.services.guild import main_guild
from vezina.stocks import store as stocks
from vezina.web import links, shell
from vezina.web.limits import RateLimit

if TYPE_CHECKING:
    from vezina.bot import Vezina
    from vezina.cogs.parlays import Parlays

log = logging.getLogger(__name__)

MAX_BODY = 16 * 1024  # bytes of a write's JSON body
PAGE_HEADER = "X-Vezina-Bet"  # a write's custom header (value "1"): see the module
JSON = "application/json"
# requests per client IP (all members at once behind the proxy) and per link
IP_BURST, IP_PER_SECOND = 600, 20.0
LINK_BURST, LINK_PER_SECOND = 60, 1.0
INT_MAX = 2**62  # a write's largest number (`read_int`), well inside SQLite's integers

# member-facing errors ({"error": text})
BAD_REQUEST = "That request couldn't be read: reload the page and try again."
NOT_FROM_PAGE = "That request didn't come from the bet page: reload it."
TOO_LARGE = "That request is too large."
SLOW_DOWN = "Too many requests: wait a moment and try again."
FAILED = "Something went wrong; it has been logged. Reload the page and try again."
BETTING_OFF = "Betting is off right now."
SLIP_CHANGED = "Your slip changed elsewhere (on Discord or in another tab); here it is."
ALREADY_PLACED = "This slip is placed already; here is the bet."
EMPTY_SLIP = "Add a leg first."
NO_STAKE = "Set your stake first."
BAD_STAKE = "Type your stake as a whole number of points, like 25."
NOT_ADDABLE = "That game can't take another leg on your slip."
NO_PROPS_LEFT = "None of this game's player bets can join your slip."
# a public bet placed on the page: where its slip went (placing POST_TEXTS' words)
POST_TEXTS = {
    POSTED: "Its slip is posted in #stocks-chat.",
    UNRECORDED: "Its slip is posted in #stocks-chat, but it won't show the result.",
    NOT_POSTED: "It couldn't be posted in #stocks-chat, so only you see it.",
}


class ApiError(Exception):
    """A request refused: its status, the member-facing text and, when the
    page must show something new, the link's state now."""

    def __init__(self, status: int, text: str, state: dict[str, Any] | None = None) -> None:
        super().__init__(text)
        self.status = status
        self.text = text
        self.state = state

    def response(self) -> web.Response:
        body: dict[str, Any] = {"error": self.text}
        if self.state is not None:
            body["state"] = self.state
        return web.json_response(body, status=self.status)


@dataclass(frozen=True)
class Visit:
    """A request on a live link: the link as read, its token (a secret: never
    logged), the owner (a guild member), the time, the path's other
    parameters and a write's JSON body."""

    token: str
    link: links.BetLink
    member: Any
    now: datetime
    params: Mapping[str, str]
    body: dict[str, Any]


# ---- JSON shapes (pure) -------------------------------------------------------


def _iso(at: datetime | None) -> str | None:
    return at.astimezone(UTC).isoformat() if at is not None else None


def _seconds(age: timedelta | None) -> int | None:
    return None if age is None else max(0, int(age.total_seconds()))


def draft_json(draft: Draft) -> dict[str, Any]:
    return {"legs": list(draft.legs), "stake": draft.stake, "public": draft.public}


def _key_title(key: str, n: int) -> str:
    """A leg not on offer: its pick as its key says, else "Leg N"."""
    picked = Draft((key,)).picks()[0]
    return pick_text(picked[1]) if picked is not None else f"Leg {n + 1}"


def leg_json(
    key: str, n: int, offer: Offer | None, refusal: str | None, price: LegPrice | None
) -> dict[str, Any]:
    """Leg `n` of a priced draft (`slip_json`); not on offer: no game or odds."""
    found = offer is not None
    return {
        "key": key,
        "game_id": offer.game_id if found else None,
        "title": leg_title(offer) if found else _key_title(key, n),
        "odds_milli": offer.odds_milli if found else None,
        "odds_text": odds_text(offer.odds_milli) if found else None,
        "odds_so_far_milli": price.odds_so_far if price is not None else None,
        "cashout": price.cashout if price is not None else None,
        "refusal": refusal,
    }


def slip_json(draft: Draft, priced: DraftPrice) -> dict[str, Any]:
    """The draft priced now (tree.price_draft): per leg its title and odds,
    the combined odds and running cashout up to it (a refused leg has none,
    and `refusal` says why placing refuses it), the kind, a same game
    parlay's trim, the total odds, what a win pays and the odds' age."""
    pricing = priced.pricing
    prices = iter(pricing.legs)  # the legs not refused, in order
    legs = [
        leg_json(
            key,
            n,
            priced.offers[n],
            priced.refusals.get(n),
            next(prices) if n not in priced.refusals else None,
        )
        for n, key in enumerate(draft.legs)
    ]
    factor = pricing.same_game_factor_milli
    same_game = None
    if factor is not None:
        kept = [
            offer.odds_milli
            for n, offer in enumerate(priced.offers)
            if offer is not None and n not in priced.refusals
        ]
        same_game = {
            "factor_milli": factor,
            "text": same_game_text(kept, factor).replace("**", ""),
        }
    priced_legs = bool(pricing.legs)
    return {
        "kind": pricing.kind,
        "legs": legs,
        "same_game": same_game,
        "odds_milli": pricing.odds_milli if priced_legs else None,
        "odds_text": odds_text(pricing.odds_milli) if priced_legs else None,
        "too_short": TOO_SHORT if priced_legs and pricing.odds_milli <= MILLI else None,
        "payout": pricing.payout,
        "odds_age_seconds": _seconds(priced.age),
        "odds_age_text": age_text(priced.age) if priced.age is not None else None,
    }


def bet_json(parlay: Parlay) -> dict[str, Any]:
    """A placed bet: its legs and their status (open, won, lost, push, void),
    what it pays if it wins (re-priced after a push or void) and its result."""
    factor = parlay.same_game_factor_milli
    return {
        "id": parlay.id,
        "kind": parlay.kind,
        "stake": parlay.stake,
        "odds_milli": parlay.odds_milli,
        "odds_text": odds_text(parlay.odds_milli),
        "same_game_factor": decimal_text(factor) if factor is not None else None,
        "status": parlay.status,
        "payout_if_won": parlay.payout_if_won,
        "payout": parlay.payout,
        "result": result_text(parlay),
        "placed_at": _iso(parlay.placed_at),
        "settled_at": _iso(parlay.settled_at),
        "legs": [
            {
                "no": placed.leg_no,
                "game_id": placed.leg.game_id,
                "title": (
                    f"{placed.leg.away} @ {placed.leg.home}: {pick_text(placed.leg.selection)}"
                ),
                "start": _iso(placed.leg.start),
                "odds_milli": placed.leg.odds_milli,
                "odds_text": odds_text(placed.leg.odds_milli),
                "status": placed.grade or OPEN,
            }
            for placed in parlay.legs
        ],
    }


def side_json(offer: Offer) -> dict[str, Any]:
    """A bet a leg may be: its key (for the draft), label and odds."""
    return {
        "key": offer_key(offer.game_id, offer.selection),
        "label": bet_label(offer),
        "odds_milli": offer.odds_milli,
        "odds_text": odds_text(offer.odds_milli),
    }


def slip_legs(draft: Draft, offered: Sequence[Offer], now: datetime) -> list[Offer]:
    """The draft's legs as on offer now, without those placing refuses: what
    the next leg's rules go by (as the panel's slip after load_draft)."""
    found, refused = tree.draft_legs(draft, offered, now)
    return [offer for n, offer in enumerate(found) if offer is not None and n not in refused]


def games_json(
    legs: Sequence[Offer], offered: Sequence[Offer], *, max_legs: int, props_offered: bool
) -> list[dict[str, Any]]:
    """The games on offer, the earliest first (their teams' abbrevs and
    names, the panel's title); those a next leg may be on
    (tree.leg_games) with its `branch` ("first": an empty slip's, "parlay":
    another game, "same_game": more bets on the slip's game), bet types
    (tree.KINDS' keys, "props" fetched by the props endpoint) and each game
    market's sides (tree.leg_offers); the others with `branch` None."""
    addable = set(tree.leg_games(legs, offered, max_legs=max_legs, props_offered=props_offered))
    taken = tree.taken(legs)
    firsts: dict[int, Offer] = {}
    for offer in sorted(offered, key=lambda o: (o.start, o.game_id)):
        firsts.setdefault(offer.game_id, offer)
    games = []
    for game_id, first in firsts.items():
        game: dict[str, Any] = {
            "id": game_id,
            "away": first.away,
            "home": first.home,
            "away_name": team_name(first.away),
            "home_name": team_name(first.home),
            "title": game_title(first),
            "start": _iso(first.start),
            "on_slip": game_id in taken,
            "branch": None,
            "bet_types": [],
            "sides": {},
        }
        if game_id in addable:
            fitting = tree.leg_offers(legs, offered, game_id, max_legs)
            game["branch"] = "first" if not legs else "same_game" if game_id in taken else "parlay"
            game["bet_types"] = [
                {"key": kind, "name": KINDS[kind][0], "description": KINDS[kind][1]}
                for kind in tree.bet_types(fitting, game_id, props_offered)
            ]
            game["sides"] = {
                market: [
                    side_json(o)
                    for o in sorted(
                        (o for o in fitting if o.selection.market == market), key=side_order
                    )
                ]
                for market in (MONEYLINE, PUCKLINE, TOTAL)
                if any(o.selection.market == market for o in fitting)
            }
        games.append(game)
    return games


def props_json(game_id: int, props: Sequence[Offer], teams: dict[int, str]) -> list[dict[str, Any]]:
    """A game's player props a next leg may be, by player, market, line and side."""
    return [
        {
            **side_json(o),
            "player_id": o.selection.player_id,
            "player": o.selection.player,
            "team": teams.get(o.selection.player_id or 0),
            "market": o.selection.market,
            "market_name": PROP_TITLES.get(o.selection.market, o.selection.market),
            "pick": prop_pick_text(o.selection),
        }
        for o in sorted(props, key=lambda o: (o.selection.player or "", choice_order(o)))
        if o.game_id == game_id
    ]


# ---- reading a write's body ---------------------------------------------------


def read_int(data: dict[str, Any], name: str) -> int:
    """A whole number from 0 to INT_MAX (SQLite binds no bigger one)."""
    value = data.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= INT_MAX:
        raise ApiError(400, BAD_REQUEST)
    return value


def read_bool(data: dict[str, Any], name: str) -> bool:
    value = data.get(name)
    if not isinstance(value, bool):
        raise ApiError(400, BAD_REQUEST)
    return value


def read_draft(data: Any, max_legs: int) -> Draft:
    """A draft sent by the page: {legs: [offer keys], stake: points or null,
    public: bool}. Its legs are checked only when priced (refusals) and placed."""
    if not isinstance(data, dict):
        raise ApiError(400, BAD_REQUEST)
    legs, stake = data.get("legs"), data.get("stake")
    if not isinstance(legs, list) or not all(isinstance(key, str) for key in legs):
        raise ApiError(400, BAD_REQUEST)
    public = read_bool(data, "public")
    if stake is not None and (
        isinstance(stake, bool) or not isinstance(stake, int) or not 1 <= stake <= STAKE_MAX
    ):
        raise ApiError(422, BAD_STAKE)
    if (error := leg_count_error(len(legs), max_legs)) is not None:
        raise ApiError(422, error)
    return Draft(tuple(legs), stake, public)


# ---- the handlers -------------------------------------------------------------

Handle = Callable[[Visit], Awaitable[web.StreamResponse]]


class BetApi:
    """The link paths of `bot`'s bet page and their rate limits."""

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.per_ip = RateLimit(IP_BURST, IP_PER_SECOND)
        self.per_link = RateLimit(LINK_BURST, LINK_PER_SECOND)

    def add_routes(self, app: web.Application) -> None:
        """After every fixed path (healthz, static files): /<token> takes any one segment."""
        app.router.add_get("/{token}", self.endpoint(self.page))
        app.router.add_get("/{token}/api/state", self.endpoint(self.state))
        app.router.add_get("/{token}/api/games", self.endpoint(self.games))
        props_path = r"/{token}/api/games/{game_id:\d{1,12}}/props"
        app.router.add_get(props_path, self.endpoint(self.props))
        app.router.add_put("/{token}/api/draft", self.endpoint(self.save, writes=True))
        app.router.add_post("/{token}/api/place", self.endpoint(self.place, writes=True))

    def endpoint(self, handle: Handle, *, writes: bool = False) -> Handler:
        """`handle` behind the link's checks (see the module): rate limits, a
        live link of a member (else the plain 404), a write's content type,
        header and body; an ApiError as its JSON, a failure logged and FAILED."""

        async def serve(request: web.Request) -> web.StreamResponse:
            clock = time.monotonic()
            now = datetime.now(UTC)
            token = request.match_info["token"]
            shaped = links.TOKEN_SHAPE.fullmatch(token)  # not a token: no lookup
            link = await links.lookup(self.bot.db, token, now) if shaped else None
            member = await self.owner(link) if link is not None else None
            if link is None or member is None:
                # only what finds no link counts against the client IP: a
                # scanner's paths can't hold the members' live links back
                if (wait := self.per_ip.wait(request.remote or "", clock)) is not None:
                    return slow_down(wait)
                raise web.HTTPNotFound
            if (wait := self.per_link.wait(link.token_hash, clock)) is not None:
                return slow_down(wait)
            try:
                body = await read_body(request) if writes else {}
                return await handle(Visit(token, link, member, now, request.match_info, body))
            except ApiError as refused:
                return refused.response()
            except web.HTTPException:
                raise
            except Exception:
                name = links.short(link.token_hash)
                log.exception("the bet page's %s failed (link %s)", handle.__name__, name)
                return ApiError(500, FAILED).response()

        return serve

    async def owner(self, link: links.BetLink) -> Any | None:
        """The link's owner as a guild member, or None: no longer in the
        guild, or exiled (the stored list or the Exiled role), who Discord
        refuses every interaction (Vezina.guard_interactions)."""
        guild = main_guild(self.bot)
        member = guild.get_member(link.user_id) if guild is not None else None
        if member is None:
            return None
        exiled_role = self.bot.config.roles.exiled
        if any(role.name == exiled_role for role in member.roles):
            return None
        if await exile_store.is_exiled(self.bot.db, link.user_id):
            return None
        return member

    def parlays(self) -> Parlays:
        cog: Parlays | None = loaded_cog(self.bot, "Parlays")
        if cog is None:
            raise ApiError(503, BETTING_OFF)
        return cog

    # ---- the state ----------------------------------------------------------

    async def state_json(self, link: links.BetLink, member: Any, now: datetime) -> dict[str, Any]:
        """The page's state of `link`:

        {"member": {"name", "cash"}, "version", "limits": {"max_legs",
        "max_stake" (0: none)}, "problem" (why the odds couldn't be refreshed,
        or null), and either "draft" + "slip" (slip_json; "bet" null) or "bet"
        (bet_json; "draft" and "slip" null) once placed}."""
        config = self.bot.config.parlays
        account = await stocks.account(self.bot.db, link.user_id)
        state: dict[str, Any] = {
            "member": {"name": member.display_name, "cash": account.cash},
            "version": link.version,
            "limits": {"max_legs": config.max_legs, "max_stake": config.max_stake},
            "problem": None,
            "draft": None,
            "slip": None,
            "bet": None,
        }
        if link.parlay_id is not None:
            parlay = await store.get(self.bot.db, link.parlay_id)
            if parlay is None:  # deleted meanwhile (its link goes with it)
                raise web.HTTPNotFound
            state["bet"] = bet_json(parlay)
            return state
        betting = self.parlays().betting()
        draft = link.draft or Draft()
        offered, problem = await draft_offers(betting, draft, now)
        priced = tree.price_draft(
            draft,
            offered,
            now=now,
            same_game_factor_milli=betting.same_game_factor(),
            max_payout=config.max_payout,
        )
        state.update(problem=problem, draft=draft_json(draft), slip=slip_json(draft, priced))
        return state

    async def current(self, visit: Visit) -> dict[str, Any]:
        """The state of the visit's link as it is now (read again)."""
        link = await links.lookup(self.bot.db, visit.token, visit.now)
        if link is None:
            raise web.HTTPNotFound
        return await self.state_json(link, visit.member, visit.now)

    async def page(self, visit: Visit) -> web.StreamResponse:
        """The page with the link's state, or why there is none (BETTING_OFF)."""
        try:
            data = {"state": await self.visit_state(visit)}
        except ApiError as refused:
            data = {"error": refused.text}
        return web.Response(text=shell.html(data), content_type="text/html")

    async def state(self, visit: Visit) -> web.StreamResponse:
        return web.json_response(await self.state_json(visit.link, visit.member, visit.now))

    # ---- what a next leg may be ---------------------------------------------

    async def next_legs(self, visit: Visit) -> tuple[list[Offer], list[Offer], str | None]:
        """(the draft's legs as on offer now, what's on offer, why the odds
        couldn't be refreshed); a placed link's draft can take no leg."""
        if visit.link.parlay_id is not None:
            raise ApiError(409, ALREADY_PLACED, await self.visit_state(visit))
        draft = visit.link.draft or Draft()
        offered, problem = await draft_offers(self.parlays().betting(), draft, visit.now)
        legs = slip_legs(draft, offered, visit.now)
        return legs, offered, problem

    async def visit_state(self, visit: Visit) -> dict[str, Any]:
        """The state of the visit's link as read for this request."""
        return await self.state_json(visit.link, visit.member, visit.now)

    async def games(self, visit: Visit) -> web.StreamResponse:
        """{"version", "adds": {"other_game", "same_game"} (tree.adds), "games":
        games_json, "problem"}."""
        legs, offered, problem = await self.next_legs(visit)
        max_legs = self.bot.config.parlays.max_legs
        props_offered = self.parlays().odds.props_offered()
        other_game, same_game = tree.adds(
            legs, offered, max_legs=max_legs, props_offered=props_offered
        )
        return web.json_response(
            {
                "version": visit.link.version,
                "adds": {"other_game": other_game, "same_game": same_game},
                "games": games_json(legs, offered, max_legs=max_legs, props_offered=props_offered),
                "problem": problem,
            }
        )

    async def props(self, visit: Visit) -> web.StreamResponse:
        """{"game_id", "props": props_json (those a next leg may be), "problem"
        (why there are none, OddsService's words)}. Only for a game a next leg
        may be on (else 422 NOT_ADDABLE: nothing fetched)."""
        game_id = int(visit.params["game_id"])
        legs, offered, _ = await self.next_legs(visit)
        max_legs = self.bot.config.parlays.max_legs
        props_offered = self.parlays().odds.props_offered()
        if game_id not in tree.leg_games(
            legs, offered, max_legs=max_legs, props_offered=props_offered
        ):
            raise ApiError(422, NOT_ADDABLE)
        found, teams, problem = await self.parlays().betting().game_props(game_id, visit.now)
        allowed = tree.leg_offers(legs, found, game_id, max_legs)
        if found and not allowed:
            problem = NO_PROPS_LEFT
        return web.json_response(
            {"game_id": game_id, "props": props_json(game_id, allowed, teams), "problem": problem}
        )

    # ---- writes -------------------------------------------------------------

    async def save(self, visit: Visit) -> web.StreamResponse:
        """PUT {"draft": {legs, stake, public}, "version"}: the state with the
        draft saved and priced, or 409 with the link's state now."""
        version = read_int(visit.body, "version")
        draft = read_draft(visit.body.get("draft"), self.bot.config.parlays.max_legs)
        link = visit.link
        if link.parlay_id is not None:
            raise ApiError(409, ALREADY_PLACED, await self.visit_state(visit))
        saved = await links.save_draft(self.bot.db, visit.token, draft, version, visit.now)
        if isinstance(saved, links.Conflict):
            if saved.link is None:  # expired or revoked meanwhile
                raise web.HTTPNotFound
            now_state = await self.state_json(saved.link, visit.member, visit.now)
            text = ALREADY_PLACED if saved.link.parlay_id is not None else SLIP_CHANGED
            raise ApiError(409, text, now_state)
        link = replace(link, draft=draft, version=saved)
        return web.json_response(await self.state_json(link, visit.member, visit.now))

    async def place(self, visit: Visit) -> web.StreamResponse:
        """POST {"version", "public", "odds": [each leg's odds_milli, as shown]}:
        {"message": the receipt's line, "state": the placed bet's}, or nothing
        placed: 409 (out of date) or 422 (refused), with the state now."""
        version = read_int(visit.body, "version")
        public = read_bool(visit.body, "public")
        odds = visit.body.get("odds")
        if not isinstance(odds, list) or not all(
            isinstance(o, int) and not isinstance(o, bool) for o in odds
        ):
            raise ApiError(400, BAD_REQUEST)
        link = visit.link
        if link.parlay_id is not None:
            raise ApiError(409, ALREADY_PLACED, await self.visit_state(visit))
        if version != link.version:
            raise ApiError(409, SLIP_CHANGED, await self.visit_state(visit))
        draft = link.draft or Draft()
        if not draft.legs:
            raise ApiError(422, EMPTY_SLIP)
        if draft.stake is None:
            raise ApiError(422, NO_STAKE)
        cog = self.parlays()
        betting = cog.betting()
        offered, _ = await draft_offers(betting, draft, visit.now)
        found, refused = tree.draft_legs(draft, offered, visit.now)
        if refused:
            n = min(refused)
            offer = found[n]
            title = leg_title(offer) if offer is not None else _key_title(draft.legs[n], n)
            text = f"{NOT_PLACED} {title}: {refused[n]}"
            raise ApiError(409, text, await self.visit_state(visit))
        legs = [offer for offer in found if offer is not None]
        if len(odds) != len(legs):
            raise ApiError(409, ODDS_MOVED, await self.visit_state(visit))
        agreed = [(o.game_id, o.selection, shown) for o, shown in zip(legs, odds, strict=True)]
        claim = links.claim(self.bot.db, visit.token, link.user_id, version, visit.now)
        placement = await betting.place(
            link.user_id,
            replace(draft, public=public),
            agreed,
            poster=cog.page_poster(),
            now=visit.now,
            claim=claim,
        )
        parlay = placement.parlay
        if parlay is None:
            stale = bool(placement.gone) or placement.repriced is not None or placement.taken
            raise ApiError(409 if stale else 422, placement.text, await self.current(visit))
        message = f"Placed: {parlay.kind.lower()} #{parlay.id}."
        if placement.posted is not None:
            message = f"{message} {POST_TEXTS[placement.posted]}"
        return web.json_response({"message": message, "state": await self.current(visit)})


async def draft_offers(
    betting: Betting, draft: Draft, now: datetime
) -> tuple[list[Offer], str | None]:
    """What the draft's legs are priced from, and why some odds couldn't be
    refreshed: the panel's menus' offers (Betting.panel_offers, player
    props from the cache only) after the draft's player bets' games' props
    refreshed as placing refreshes them (Betting.offered_now: fresh_props,
    its window, budget and pacing), so a player-bet leg stays on offer past
    the cache's age and is shown at the price placing takes (found first)."""
    offered, problem = await betting.panel_offers(now)
    props = [pick for pick in draft.picks() if pick is not None and pick[1].is_prop]
    if not props:
        return offered, problem
    fresh, props_problem, _ = await betting.offered_now(props, now)
    problems = [text for text in (problem, props_problem) if text]
    return fresh + offered, " ".join(dict.fromkeys(problems)) or None


def slow_down(wait: float) -> web.Response:
    return web.json_response(
        {"error": SLOW_DOWN}, status=429, headers={"Retry-After": str(max(1, math.ceil(wait)))}
    )


async def read_body(request: web.Request) -> dict[str, Any]:
    """A write's JSON object (see the module: content type, PAGE_HEADER,
    MAX_BODY)."""
    if request.content_type != JSON:
        raise ApiError(415, BAD_REQUEST)
    if request.headers.get(PAGE_HEADER) != "1":
        raise ApiError(403, NOT_FROM_PAGE)
    try:
        raw = await request.read()
    except web.HTTPRequestEntityTooLarge:
        raise ApiError(413, TOO_LARGE) from None
    try:
        data = json.loads(raw)
    except ValueError:  # UnicodeDecodeError too
        raise ApiError(400, BAD_REQUEST) from None
    if not isinstance(data, dict):
        raise ApiError(400, BAD_REQUEST)
    return data
