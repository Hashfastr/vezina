"""The /bet panel's bet slip (pure: no Discord or database I/O).

A member fills a slip leg by leg from menus (cogs.parlays BetPanel), one
menu at a time. The slip's kind follows from its legs (vezina-l09): one leg
is a game bet or a player bet, legs on different games a parlay (one leg per
game), 2 legs or more on one game a same game parlay (vezina-nna; at most
one game bet and player bets, one per player: vezina.parlays.rules
same_game_error), whose odds are trimmed by its factor. An empty slip's
first leg is a game (those not started that have odds, the earliest first,
at most MENU_MAX), its bet type (Winner = the moneyline, Puck line, Total
goals, and Player bets when props are offered at all), then a side or line
with its odds. Adding to a one-leg slip first asks the bet type (`BRANCH`,
only when both are open): Add another game, making a parlay (game -> bet
type -> side), or Add player bet, player bets on its game making a same
game parlay (no bet type menu: straight to team -> player -> bet; its game
bets aren't offered, as on the bet page: vezina-8qh). A parlay's next leg
is on a game it has no leg on (the game menu leaves its games out); a same
game parlay's is a player bet on its game (no game or bet type menu; only
the bets its legs leave: `addable`). Taking legs off back to one opens
both again. Player bets go team -> player -> bet: a team with more players
than a menu holds is cut into shares by name, and a market menu comes
between player and bet only for a player with more bets than a menu holds
(a same game parlay's players with a leg aren't listed). The cog fetches a
game's props when Player bets is reached (`needs_props`, then `load_props`):
the first pick may call the odds source, a later one reads what that
fetched (OddsService.fresh_props calls again only once they are stale), so
the menus never show prices long gone.

`BetSlip` holds the menus' offers, the legs as last priced, the stake and
audience last entered, the menu reached and the notes for the next redraw.
The rules on its legs alone (kind, what one more leg may be, the price) are
vezina.parlays.tree's, shared with the bet page. Placing is
vezina.parlays.placing's: the legs go in, and `drop` / `reprice` take back
what it found (a leg gone, a price moved). With a bet link (vezina-ojs.8)
the slip is also the link's draft, shared with the bet page: `draft` is
what the panel saves, `load_draft` takes back what the page saved.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import chain

from vezina.contracts.players import normalize
from vezina.nhl.teams import BY_ABBREV
from vezina.parlays import tree
from vezina.parlays.draft import Draft
from vezina.parlays.offers import (
    PROP_ORDER,
    PROP_TITLES,
    Offer,
    choice_order,
    find,
    game_firsts,
    market_sides,
    offer_key,
    parse_key,
    start_text,
)
from vezina.parlays.rules import (
    MILLI,
    SAME_GAME_PARLAY,
    Leg,
    Selection,
    Slip,
    decimal_text,
)
from vezina.parlays.tree import KINDS, PROPS
from vezina.parlays.view import (
    odds_text,
    pick_text,
    prop_pick_text,
)
from vezina.services.text import clip

MENU_MAX = 25  # Discord's limit on a select menu's options
TEXT_MAX = 100  # ... and on an option's label and description
STAKE_MAX = 10**12  # the largest stake the Place form takes

# what the panel shows
SLIP = "slip"  # the legs, with Add leg / Remove leg / Clear / Place
ADDING = "adding"  # the menu of the leg being added
REMOVING = "removing"  # the menu of legs to take off

# the menus of adding a leg, in order
BRANCH = "branch"  # a one-leg slip's: another game or this game
GAME = "game"
KIND = "kind"
SIDE = "side"  # a game market's side or line
TEAM = "team"  # Player bets: a team's players (or a share of them)
PLAYER = "player"
MARKET = "market"  # only for a player with more bets than a menu holds
BET = "bet"  # one of the player's bets

# the BRANCH menu's choices
PARLAY = "parlay"  # another game: a parlay, one leg per game
SAME_GAME = "same_game"  # player bets on the leg's game: a same game parlay
PLACEHOLDERS = {
    BRANCH: "Bet type",
    GAME: "Pick a game",
    KIND: "Pick a bet type",
    SIDE: "Pick your bet",
    TEAM: "Pick a team",
    PLAYER: "Pick a player",
    MARKET: "Pick a market",
    BET: "Pick your bet",
}
REMOVE_PLACEHOLDER = "Take which leg off?"
STEP_SEPARATOR = " \N{RIGHTWARDS ARROW} "  # between the picks of a leg being added
NO_GAMES = "No other game has odds right now."
NO_SAME_GAME_BET = "No other bet on this game fits your slip."  # as the bet page says
PARLAY_KIND = "Parlay"  # where another game's leg takes a one-leg slip
GONE_FROM_MENU = "That isn't on offer any more; pick again."


@dataclass(frozen=True)
class Option:
    """One choice of a menu (a Discord select option)."""

    label: str
    value: str
    description: str | None = None


def option(label: str, value: str, description: str | None = None) -> Option:
    """An Option within Discord's limits."""
    described = clip(description, TEXT_MAX) if description else None
    return Option(clip(label, TEXT_MAX), value, described)


@dataclass(frozen=True)
class Path:
    """How far adding a leg got: each menu's pick so far."""

    # a one-leg slip's BRANCH: True = player bets on its game, False = another
    # game, None until picked
    same_game: bool | None = None
    game_id: int | None = None
    kind: str | None = None  # a game market (MONEYLINE, PUCKLINE, TOTAL) or PROPS
    team: str | None = None  # Player bets: the key of a PlayerShare
    player_id: int | None = None
    market: str | None = None  # only with a MARKET menu


@dataclass(frozen=True)
class PlayerShare:
    """A Player bets team menu entry: one team's players with bets, or a
    share of them (by surname) when they don't fit in one menu; players the
    rosters don't place (they couldn't be read) make "Every player" (or
    "Other players")."""

    key: str
    label: str
    player_ids: tuple[int, ...]


def team_name(abbrev: str) -> str:
    """ "Toronto Maple Leafs" for "TOR" (an unknown abbrev as it is)."""
    team = BY_ABBREV.get(abbrev)
    return team.name if team else abbrev


def game_title(offer: Offer) -> str:
    """ "BOS @ TOR · Sat 7:00 PM ET"."""
    return f"{offer.away} @ {offer.home} · {start_text(offer.start)}"


def leg_title(offer: Offer | Leg) -> str:
    """ "BOS @ TOR: TOR moneyline" (a leg on offer, or a placed bet's)."""
    return f"{offer.away} @ {offer.home}: {pick_text(offer.selection)}"


def key_title(key: str, n: int) -> str:
    """Leg `n` (from 0) known only by its offer key (not on offer): its pick
    as the key says ("TOR moneyline"), else "Leg N". The panel and the bet
    page name it alike."""
    picked = parse_key(key)
    return pick_text(picked[1]) if picked is not None else f"Leg {n + 1}"


def branch_options(
    same_game_factor_milli: int, *, other_game: bool, same_game: bool
) -> list[Option]:
    """A one-leg slip's BRANCH menu, "Bet type": Add another game
    (`other_game`: one is on offer) and Add player bet on the leg's game
    (`same_game`), with the same game factor as the bet page writes it
    ("0.85")."""
    found = []
    if other_game:
        found.append(option("Add another game", PARLAY))
    if same_game:
        factor = decimal_text(same_game_factor_milli)
        found.append(
            option("Add player bet", SAME_GAME, f"Same-game parlay adds {factor} multiplier")
        )
    return found


def game_options(offered: Iterable[Offer], taken: Collection[int]) -> list[Option]:
    """The games on offer that have no leg on the slip (`taken`), the earliest
    first, at most MENU_MAX: "BOS @ TOR · Sat 7:00 PM ET"."""
    games = [o for game_id, o in game_firsts(offered).items() if game_id not in taken]
    return [
        option(game_title(o), str(o.game_id), f"{team_name(o.away)} at {team_name(o.home)}")
        for o in games[:MENU_MAX]
    ]


def kind_options(offered: Iterable[Offer], game_id: int, props: bool) -> list[Option]:
    """The game's bet types: the markets it has odds in, and Player bets when
    `props` (props are offered at all; the game's are fetched when picked:
    tree.bet_types)."""
    return [option(KINDS[kind], kind) for kind in tree.bet_types(offered, game_id, props)]


def bet_label(offer: Offer) -> str:
    """A pick with its odds, as the panel's menus and the bet page's list it:
    "TOR moneyline -150 (1.666)"; a player's bet without his name: "Over 1.5
    points -105 (1.95)"."""
    sel = offer.selection
    pick = prop_pick_text(sel) if sel.is_prop else pick_text(sel)
    return f"{pick[:1].upper()}{pick[1:]} {odds_text(offer.odds_milli)}"


def side_options(offered: Iterable[Offer], game_id: int, market: str) -> list[Option]:
    """The sides (and lines) of one of the game's markets with their odds:
    away before home, over before under."""
    picks = market_sides((o for o in offered if o.game_id == game_id), market)
    return [option(bet_label(o), offer_key(o.game_id, o.selection)) for o in picks[:MENU_MAX]]


def _surname_order(name: str) -> tuple[str, str]:
    words = normalize(name).split()
    return (words[-1] if words else "", " ".join(words))


def _share_label(name: str, players: Sequence[str], whole: bool) -> str:
    """A share's label: the team's, plus the initials it runs between when
    the team is cut ("TOR: Toronto Maple Leafs (A-K)")."""
    if whole:
        return name
    first, last = _surname_order(players[0])[0][:1], _surname_order(players[-1])[0][:1]
    return f"{name} ({first.upper()}-{last.upper()})"


def player_shares(props: Sequence[Offer], teams: Mapping[int, str]) -> list[PlayerShare]:
    """The Player bets team menu of one game's props: the away team's players,
    then the home team's (then any the rosters don't place), each cut into
    shares of at most MENU_MAX by surname."""
    names: dict[str | None, dict[int, str]] = {}
    away = home = None
    for offer in props:
        away, home = offer.away, offer.home
        player_id = offer.selection.player_id
        if player_id is not None:
            names.setdefault(teams.get(player_id), {})[player_id] = offer.selection.player
    order = sorted(names, key=lambda t: (t is None, t != away, t != home, t or ""))
    shares = []
    for team in order:
        players = sorted(names[team].items(), key=lambda p: (_surname_order(p[1]), p[0]))
        chunks = [players[i : i + MENU_MAX] for i in range(0, len(players), MENU_MAX)]
        if team is not None:
            title = f"{team}: {team_name(team)}"
        else:
            title = "Every player" if len(names) == 1 else "Other players"
        for n, chunk in enumerate(chunks):
            label = _share_label(title, [name for _, name in chunk], len(chunks) == 1)
            ids = tuple(player_id for player_id, _ in chunk)
            shares.append(PlayerShare(f"{team or ''}:{n}", label, ids))
    return shares


def share_options(shares: Sequence[PlayerShare]) -> list[Option]:
    found = []
    for share in shares[:MENU_MAX]:
        n = len(share.player_ids)
        found.append(option(share.label, share.key, f"{n} player{'s' if n != 1 else ''} with bets"))
    return found


def player_options(props: Sequence[Offer], share: PlayerShare) -> list[Option]:
    """The share's players, each with the markets he has bets in."""
    found = []
    for player_id in share.player_ids:
        bets = [o for o in props if o.selection.player_id == player_id]
        if not bets:
            continue
        markets = {o.selection.market for o in bets}
        listed = " · ".join(PROP_TITLES[m] for m in PROP_ORDER if m in markets)
        found.append(option(bets[0].selection.player, str(player_id), listed))
    return found


def player_bets(props: Iterable[Offer], player_id: int, market: str | None = None) -> list[Offer]:
    """The player's bets (in `market` only, if given), by market, line and side."""
    return sorted(
        (
            o
            for o in props
            if o.selection.player_id == player_id
            and (market is None or o.selection.market == market)
        ),
        key=choice_order,
    )


def market_options(bets: Sequence[Offer]) -> list[Option]:
    """The markets of a player's bets, the most bet first, with how many bets each."""
    counts = {m: sum(o.selection.market == m for o in bets) for m in PROP_ORDER}
    return [
        option(PROP_TITLES[m], m, f"{n} bet{'s' if n != 1 else ''}") for m, n in counts.items() if n
    ]


def bet_options(bets: Sequence[Offer]) -> list[Option]:
    return [option(bet_label(o), offer_key(o.game_id, o.selection)) for o in bets[:MENU_MAX]]


def parse_stake(text: str) -> int | None:
    """A stake typed in the Place form: a whole number of points from 1 to
    STAKE_MAX ("1,000" and "1 000" too), else None."""
    digits = "".join(text.split()).replace(",", "").replace("_", "")
    if not (digits.isascii() and digits.isdigit()):
        return None
    stake = int(digits)
    return stake if 1 <= stake <= STAKE_MAX else None


@dataclass
class BetSlip:
    """One /bet panel's slip and menus (see the module). Its lasting state,
    the slip itself, is `legs`, `stake` and `public` (`draft`: a
    draft.Draft); the rest is the panel's own: the menus' offers, the menu
    reached and the notes."""

    max_legs: int
    props_offered: bool  # Player bets are on the bet type menu
    offered: list[Offer] = field(default_factory=list)  # the menus' games and their odds
    props: dict[int, list[Offer]] = field(default_factory=dict)  # by game, as last fetched
    teams: dict[int, str] = field(default_factory=dict)  # player id -> team (NHL rosters)
    legs: list[Offer] = field(default_factory=list)  # as last priced
    stake: int | None = None  # as last entered in the Place form
    public: bool = False  # ditto
    mode: str = SLIP
    path: Path = field(default_factory=Path)
    notes: list[str] = field(default_factory=list)  # shown with the next redraw
    # [parlays] same_game_factor in thousandths (the cog's; 1000 trims nothing)
    same_game_factor_milli: int = MILLI

    # ---- the slip ---------------------------------------------------------

    def taken(self) -> set[int]:
        """The games with a leg on the slip."""
        return tree.taken(self.legs)

    def same_game_id(self) -> int | None:
        """The game of a same game parlay (2 legs or more, all on one game),
        its next leg's too; None: the slip isn't one."""
        return tree.same_game_id(self.legs)

    def next_game_id(self) -> int | None:
        """The game the next leg must be on: a same game parlay's, or a one-leg
        slip's once Add player bet was picked (BRANCH); else None."""
        if (game_id := self.same_game_id()) is not None:
            return game_id
        if len(self.legs) == 1 and self.path.same_game:
            return self.legs[0].game_id
        return None

    def same_game_factor(self) -> int | None:
        """The factor the slip's odds are trimmed by: a same game parlay's, else None."""
        return tree.same_game_factor(self.legs, self.same_game_factor_milli)

    def kind(self) -> str:
        """ "Game bet", "Player bet", "Same game parlay" or "N-leg parlay" (a
        slip with legs)."""
        return tree.kind(self.legs)

    def picks(self) -> list[tuple[int, Selection]]:
        """The legs as placing prices them again: (game, pick)."""
        return [(leg.game_id, leg.selection) for leg in self.legs]

    def draft(self) -> Draft:
        """The slip's lasting state: its legs' keys, the stake and audience."""
        return Draft.of(self.legs, self.stake, self.public)

    def odds(self) -> int:
        """The legs' odds multiplied, a same game parlay's trimmed (odds_milli,
        display)."""
        return tree.slip_odds(self.legs, self.same_game_factor_milli)

    def payout(self, max_payout: int) -> int | None:
        """What a win pays at the stake last entered, or None without one."""
        factor = self.same_game_factor_milli
        return tree.price(
            self.legs, self.stake, same_game_factor_milli=factor, max_payout=max_payout
        ).payout

    def leg_lines(self) -> list[str]:
        """The legs as the panel lists them: "1. BOS @ TOR · Sat 7:00 PM ET:
        **TOR moneyline** -150 (1.666)"."""
        return [
            f"{n}. {game_title(leg)}: **{pick_text(leg.selection)}** {odds_text(leg.odds_milli)}"
            for n, leg in enumerate(self.legs, 1)
        ]

    def stake_hint(self, cash: int, max_stake: int) -> str:
        """The Place form's stake hint: the member's cash, the most a bet may
        stake ([parlays] max_stake, 0 = no limit) and what a win pays (a same
        game parlay trimmed to 1.00 or less can't be placed)."""
        most = f", at most {max_stake} a bet" if max_stake else ""
        odds = self.odds()
        pays = (
            f"A win pays {decimal_text(odds)} times the stake."
            if odds > MILLI
            else "Trimmed, these odds are too short to place."
        )
        return clip(f"You have {cash} points{most}. {pays}", TEXT_MAX)

    def note(self, text: str) -> None:
        """Show `text` with the next redraw (once)."""
        if text not in self.notes:
            self.notes.append(text)

    def clear(self) -> None:
        self.legs.clear()
        self.to_slip()
        self.note("Your slip is empty.")

    def prune(self, now: datetime, nhl_started: Collection[int] = ()) -> None:
        """Take the games started by `now` (past their odds' start, or among
        `nhl_started`: those the NHL lists as started, placing.Betting.nhl_started)
        off the menus, and their legs off the slip (with a note): bets close
        at puck drop."""
        started = {
            o.game_id
            for o in chain(self.legs, self.offered, *self.props.values())
            if o.start <= now or o.game_id in nhl_started
        }
        if not started:
            return
        had = len(self.legs)
        for leg in [leg for leg in self.legs if leg.game_id in started]:
            self.legs.remove(leg)
            self.note(f"{leg_title(leg)} is off your slip: its game has started.")
        if self.mode == ADDING and had > 1 and len(self.legs) == 1 and self.path.same_game is None:
            # a parlay cut to one leg was adding another game: that branch,
            # not BRANCH (a same game parlay's legs all come off together)
            self.path = replace(self.path, same_game=False)
        if self.mode == ADDING and self.path.game_id in started:
            self.note("That game has started: pick another.")
            # another game picked (BRANCH) stays picked: its game menu; with
            # more bets on the slip's game, that game's leg came off too
            other_game = bool(self.legs) and self.path.same_game is False
            self.path = Path(same_game=False) if other_game else Path()
        self.offered = [o for o in self.offered if o.game_id not in started]
        self.props = {g: found for g, found in self.props.items() if g not in started}

    def drop(self, gone: Mapping[int, str]) -> None:
        """Take off the legs placing found gone ({leg index: why}), with a note each."""
        for index in sorted(gone):
            self.note(f"{leg_title(self.legs[index])} is off your slip: {gone[index]}")
        self.legs = [leg for n, leg in enumerate(self.legs) if n not in gone]

    def load_draft(self, draft: Draft, now: datetime) -> dict[int, str] | None:
        """The slip as `draft` has it (saved elsewhere: the bet page,
        vezina-ojs.8): its stake and audience, and its legs as on offer in the
        menus' offers (tree.draft_legs: first refresh `offered`); those not on
        offer, started or clashing come off, with a note each. When the legs
        changed, an open menu goes back to the slip (its picks were for the
        old legs). Returns None when the legs are the slip's already, else
        the draft's legs that came off ({index: why}, tree.draft_legs')."""
        self.stake, self.public = draft.stake, draft.public
        if draft.legs == self.draft().legs:
            return None
        had = {offer_key(leg.game_id, leg.selection): leg for leg in self.legs}
        offered = list(chain(self.offered, *self.props.values()))
        found, refused = tree.draft_legs(draft, offered, now)
        for index, why in refused.items():
            leg = found[index] or had.get(draft.legs[index])
            title = leg_title(leg) if leg is not None else key_title(draft.legs[index], index)
            self.note(f"{title} is off your slip: {why}")
        self.legs = tree.kept(found, refused)
        self.to_slip()
        return refused

    def reprice(self, slip: Slip) -> None:
        """The legs at the prices placing found (`slip`, priced again)."""
        self.legs = [
            replace(
                offer,
                selection=leg.selection,
                odds_milli=leg.odds_milli,
                bookmaker=leg.bookmaker,
                priced_at=leg.priced_at,
                provider=leg.provider,
                event_id=leg.event_id,
            )
            for offer, leg in zip(self.legs, slip.legs, strict=True)
        ]

    # ---- the menus --------------------------------------------------------

    def start_adding(self) -> None:
        """Open the first menu of adding a leg, unless the slip is full: an
        empty slip's or a parlay's game, a same game parlay's player bets
        (on its legs' game: `needs_props`), a one-leg slip's BRANCH, or
        straight to the one branch open (`branches`)."""
        if len(self.legs) >= self.max_legs:
            self.note(f"A slip can have at most {self.max_legs} legs.")
            return
        self.mode, self.path = ADDING, Path()
        if (game_id := self.same_game_id()) is not None:
            self.path = self.player_bets_path(game_id)
        elif len(self.legs) == 1:
            other_game, same_game = self.branches()
            if not (other_game and same_game):  # one branch open (or none): no BRANCH menu
                self.path = self.branch_path(same_game)

    def branches(self) -> tuple[bool, bool]:
        """A one-leg slip's branches: whether another game is on offer, and
        whether player bets are (on its game: those its leg leaves are known
        once fetched): tree.branches."""
        return tree.branches(self.legs, self.offered, self.props_offered)

    def adds(self) -> tuple[bool, bool]:
        """What Add leg can add now, as the slip panel says: another game, and
        player bets on the slip's game (a one-leg slip's or a same game
        parlay's); neither on a full slip (tree.adds)."""
        return tree.adds(
            self.legs, self.offered, max_legs=self.max_legs, props_offered=self.props_offered
        )

    def branch_path(self, same_game: bool) -> Path:
        """Where a one-leg slip's branch starts: player bets on its game, or
        the game menu."""
        if same_game:
            return self.player_bets_path(self.legs[0].game_id, same_game=True)
        return Path(same_game=False)

    def player_bets_path(self, game_id: int, same_game: bool | None = None) -> Path:
        """Player bets on the slip's game, its bet type implied (vezina-8qh):
        its props read again first (`needs_props`: they move)."""
        self.props.pop(game_id, None)
        return Path(same_game=same_game, game_id=game_id, kind=PROPS)

    def start_removing(self) -> None:
        if self.legs:
            self.mode = REMOVING

    def to_slip(self) -> None:
        self.mode, self.path = SLIP, Path()

    def step(self) -> str | None:
        """The menu adding a leg is at (None: not adding)."""
        if self.mode != ADDING:
            return None
        path = self.path
        if path.game_id is None:
            return BRANCH if len(self.legs) == 1 and path.same_game is None else GAME
        if path.kind is None or (path.kind == PROPS and path.game_id not in self.props):
            return KIND
        if path.kind != PROPS:
            return SIDE
        if path.team is None:
            return TEAM
        if path.player_id is None:
            return PLAYER
        props = self.addable(self.props[path.game_id])
        if path.market is None and len(player_bets(props, path.player_id)) > MENU_MAX:
            return MARKET
        return BET

    def at_first_menu(self) -> bool:
        """Whether adding a leg is at its first menu, where Back is to the slip:
        an empty slip's or a parlay's game, a same game parlay's team, a
        one-leg slip's BRANCH (or, when it had one branch open, that
        branch's first menu)."""
        path = self.path
        if self.same_game_id() is not None:
            return path.team is None
        if len(self.legs) == 1:
            if path.same_game is None:
                return True
            if all(self.branches()):  # Back goes to the BRANCH menu
                return False
            return path.team is None if path.same_game else path.game_id is None
        return path.game_id is None

    def addable(self, offered: Iterable[Offer]) -> list[Offer]:
        """Of `offered`, what the next leg may be when it must be on
        `next_game_id` (a same game parlay's): on that game, clashing with
        none of the legs (tree.addable); else all of it (the game menu leaves
        out the games taken)."""
        if (game_id := self.next_game_id()) is None:
            return list(offered)
        return tree.addable(self.legs, offered, game_id)

    def fits(self, offer: Offer) -> bool:
        """Whether `offer` can join the slip's legs (the menus list only
        those): tree.fits, on the branch a one-leg slip's adding picked."""
        branch = self.path.same_game
        on_game = bool(self.legs) and offer.game_id == self.legs[0].game_id
        if len(self.legs) == 1 and branch is not None and on_game != branch:
            return False
        return tree.fits(self.legs, offer, self.max_legs)

    def placeholder(self) -> str:
        step = self.step()
        return PLACEHOLDERS[step] if step is not None else REMOVE_PLACEHOLDER

    def shares(self) -> list[PlayerShare]:
        game_id = self.path.game_id
        props = self.addable(self.props.get(game_id, [])) if game_id is not None else []
        return player_shares(props, self.teams)

    def options(self) -> list[Option]:
        """The menu shown now (none on the slip itself)."""
        if self.mode == REMOVING:
            return [
                option(f"{n}. {leg_title(leg)}", str(n - 1), odds_text(leg.odds_milli))
                for n, leg in enumerate(self.legs, 1)
            ]
        step, path = self.step(), self.path
        game_id = path.game_id
        if step is None:
            return []
        if step == BRANCH:
            other_game, same_game = self.branches()
            factor = self.same_game_factor_milli
            return branch_options(factor, other_game=other_game, same_game=same_game)
        if game_id is None:  # the GAME menu
            return game_options(self.offered, self.taken())
        if step == KIND:
            return kind_options(self.addable(self.offered), game_id, self.props_offered)
        if step == SIDE:
            return side_options(self.addable(self.offered), game_id, path.kind or "")
        props = self.addable(self.props.get(game_id, []))
        if step == TEAM:
            return share_options(self.shares())
        if step == PLAYER:
            share = next((s for s in self.shares() if s.key == path.team), None)
            return player_options(props, share) if share is not None else []
        if path.player_id is None:  # never: MARKET and BET come after PLAYER
            return []
        bets = player_bets(props, path.player_id, path.market)
        return market_options(bets) if step == MARKET else bet_options(bets)

    def choose(self, value: str) -> bool:
        """Apply a pick from the menu shown; False (with a note) when it isn't
        on that menu any more."""
        if value not in {o.value for o in self.options()}:
            self.note(GONE_FROM_MENU)
            return False
        if self.mode == REMOVING:
            leg = self.legs.pop(int(value))
            self.note(f"Taken off: {leg_title(leg)}.")
            self.to_slip()
            return True
        step, path = self.step(), self.path
        if step == BRANCH:
            self.path = self.branch_path(value == SAME_GAME)
        elif step == GAME:
            self.path = replace(path, game_id=int(value))
        elif step == KIND:
            if value == PROPS and path.game_id is not None:
                self.props.pop(path.game_id, None)  # read again: `needs_props`
            self.path = replace(path, kind=value)
        elif step == TEAM:
            self.path = replace(path, team=value)
        elif step == PLAYER:
            self.path = replace(path, player_id=int(value))
        elif step == MARKET:
            self.path = replace(path, market=value)
        else:  # SIDE or BET: the leg itself
            self.add_leg(value, self.props.get(path.game_id or 0, []) if step == BET else None)
        return True

    def add_leg(self, key: str, props: Sequence[Offer] | None) -> None:
        """Put the offer `key` names (one of `props`, else a game market's) on the slip."""
        parsed = parse_key(key)
        offer = find(self.offered if props is None else props, *parsed) if parsed else None
        if offer is None or not self.fits(offer):  # the menus exclude both
            self.note(GONE_FROM_MENU)
            return
        self.legs.append(offer)
        self.note(f"Added: {leg_title(offer)} {odds_text(offer.odds_milli)}.")
        self.to_slip()

    def back(self) -> None:
        """Up one menu; from the first one (`at_first_menu`, or the remove
        menu) to the slip."""
        path = self.path
        if self.mode != ADDING or self.at_first_menu():
            self.to_slip()
        elif path.market is not None:
            self.path = replace(path, market=None)
        elif path.player_id is not None:
            self.path = replace(path, player_id=None)
        elif path.team is not None:
            self.path = replace(path, team=None)
        elif path.same_game:
            self.path = Path()  # a one-leg slip's player bets: the BRANCH menu
        elif path.kind is not None:
            self.path = replace(path, kind=None)
        elif path.game_id is not None:
            self.path = replace(path, game_id=None)  # the game menu
        else:
            self.path = Path()  # a one-leg slip's BRANCH menu

    def tidy(self) -> None:
        """Back out of a menu left with nothing on it (its game's odds went
        away, the last leg was taken off, the slip's game has no player left
        to bet on): a menu needs an option."""
        while self.mode != SLIP and not self.options():
            if self.mode == ADDING:
                self.note(self.empty_menu_note())
            self.back()

    def empty_menu_note(self) -> str:
        """Why the adding menu reached is empty: no game, no player bet on the
        slip's game fits the slip (the bet page's words), or its offers went."""
        if self.path.game_id is None:
            return NO_GAMES
        if self.step() == TEAM and self.path.game_id == self.next_game_id():
            return NO_SAME_GAME_BET
        return GONE_FROM_MENU

    def needs_props(self) -> int | None:
        """The game whose props a Player bets pick needs fetched first (each
        pick: they may have moved since), or None."""
        path = self.path
        if self.mode == ADDING and path.kind == PROPS and path.game_id not in self.props:
            return path.game_id
        return None

    def load_props(
        self, game_id: int, found: Sequence[Offer], teams: Mapping[int, str], problem: str | None
    ) -> None:
        """The game's props as fetched (`teams`: their players' teams), or why
        there are none (`problem`, member-facing): then back a menu, to the
        bet types (or, for player bets on the slip's game, BRANCH or the
        slip)."""
        if found:
            self.props[game_id] = list(found)
            self.teams.update(teams)
            return
        self.note(problem or "No player bets on this game right now.")
        if self.mode == ADDING and self.path.game_id == game_id:
            self.back()

    def adding_text(self) -> str | None:
        """Where adding a leg stands, its picks so far joined by arrows: "BOS @
        TOR · Sat 7:00 PM ET -> Player bets -> TOR: Toronto Maple Leafs ->
        Auston Matthews" (an arrow, not "->"; None: not adding); a one-leg
        slip's starts with the kind its branch makes: "Parlay" (another game)
        or "Same game parlay"."""
        if self.mode != ADDING:
            return None
        path = self.path
        game = next(
            (o for o in chain(self.offered, *self.props.values()) if o.game_id == path.game_id),
            None,
        )
        parts = []
        if len(self.legs) == 1 and path.same_game is not None:
            parts.append(SAME_GAME_PARLAY if path.same_game else PARLAY_KIND)
        if game is not None:
            parts.append(game_title(game))
        if path.kind is not None:
            parts.append(KINDS[path.kind])
        share = next((s for s in self.shares() if s.key == path.team), None)
        if share is not None:
            parts.append(share.label)
        if path.player_id is not None and path.game_id in self.props:
            bets = player_bets(self.props[path.game_id], path.player_id)
            if bets:
                parts.append(bets[0].selection.player)
        if path.market is not None:
            parts.append(PROP_TITLES[path.market])
        return STEP_SEPARATOR.join(parts)
