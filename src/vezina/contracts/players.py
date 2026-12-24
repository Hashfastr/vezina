"""The NHL player index behind /contract: who plays in the league now, and which
player a typed name means. Pure.

Built from the 32 NHL rosters (`parse_roster`), kept as JSON (`dumps`/`loads`)
so autocomplete works right after a restart. Matching (`PlayerIndex.search`)
ignores case, accents and punctuation ("stutzle", "jt miller", "oreilly"),
knows short first names ("zach" is "Zachary"), takes last names alone
("mcdavid") and initials ("q hughes"), and forgives typos ("quin hughs").
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from typing import Any

# First names that can mean the same player: short forms ("Zach Bolduc" is
# "Zachary") and transliterations ("Yegor" is "Egor"). A name in several groups
# matches all of them; that only adds candidates, each checked by NHL id.
FIRST_NAME_GROUPS = (
    ("alexander", "alexandre", "alex"),
    ("alexei", "alexey", "aleksei", "alexi"),
    ("andrew", "andy"),
    ("anthony", "tony"),
    ("arseny", "arseni", "arseniy"),
    ("benjamin", "ben"),
    ("cameron", "cam"),
    ("christopher", "chris"),
    ("daniel", "dan", "danny"),
    ("dmitri", "dmitry", "dmitriy"),
    ("edward", "eddie"),
    ("egor", "yegor"),
    ("evgeni", "evgeny", "evgenii", "yevgeni"),
    ("frederick", "freddie"),
    ("gabriel", "gabe"),
    ("ilya", "ilia"),
    ("ivan", "iwan"),
    ("jacob", "jake"),
    ("james", "jim", "jimmy"),
    ("jonathan", "jon", "jonny"),
    ("joseph", "joe"),
    ("joshua", "josh"),
    ("kenneth", "kenny"),
    ("kirill", "kiril"),
    ("matthew", "matt", "matty"),
    ("maxim", "maksim", "max"),
    ("maximilian", "max"),
    ("maxwell", "max"),
    ("michael", "mike"),
    ("mikhail", "mikhael"),
    ("mitchell", "mitch"),
    ("nathan", "nate"),
    ("nicholas", "nicolas", "nick"),
    ("nikolai", "nikolay"),
    ("patrick", "pat"),
    ("philip", "phillip", "phil"),
    ("robert", "rob", "bobby"),
    ("samuel", "sam"),
    ("sergei", "sergey"),
    ("thomas", "tom", "tommy"),
    ("timothy", "tim"),
    ("vasili", "vasily", "vasiliy"),
    ("vincent", "vinnie"),
    ("vladislav", "vlad"),
    ("william", "will"),
    ("yaroslav", "jaroslav"),
    ("zachary", "zach", "zack", "zac"),
)
_ALIASES: dict[str, set[str]] = {}
for _group in FIRST_NAME_GROUPS:
    for _name in _group:
        _ALIASES.setdefault(_name, set()).update(n for n in _group if n != _name)
# Russian surnames: "Silaev" is also written "Silayev"
_LAST_VARIANTS = (
    (re.compile(r"([aeiou])ev\b"), r"\1yev"),
    (re.compile(r"([aeiou])yev\b"), r"\1ev"),
)

# match scores (search keeps everything above FUZZY_FLOOR)
EXACT = 100
LAST_NAME = 90
FIRST_NAME = 85  # close enough to a last name that "connor" lists both kinds
PREFIX = 80
CONTAINS = 70
FUZZY_MAX = 60  # a perfect fuzzy match; typos score below
FUZZY_FLOOR = 0.75  # similarity (0-1) a typo'd name needs to count at all
CLEAR_LEAD = 5  # a best match more than this ahead of the next is "the" player
# Longest text matched, well past any NHL name: fuzzy matching costs grow with
# the query's length, and it runs on the event loop at each autocomplete keystroke.
MAX_QUERY_LENGTH = 64


def normalize(text: str) -> str:
    """Lower case ASCII words separated by single spaces: accents dropped, dots
    and apostrophes removed ("J.T. O'Reilly" -> "jt oreilly"), other
    punctuation a space ("Ekman-Larsson" -> "ekman larsson")."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[.'`]", "", text)  # a curly apostrophe is gone already (not ASCII)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def _query(text: str) -> str:
    """`text` normalized for matching and cut to MAX_QUERY_LENGTH, before and
    after normalizing (one character can normalize to several: "㎯" -> "rads2")."""
    return normalize(text[:MAX_QUERY_LENGTH])[:MAX_QUERY_LENGTH].rstrip()


def first_names(first: str) -> list[str]:
    """`first` and the other ways of writing it ("Zachary": zac, zach, zack)."""
    return [first, *sorted(_ALIASES.get(normalize(first), ()))]


def last_names(last: str) -> list[str]:
    """`last` and its other transliterations ("Silaev": silayev)."""
    variants = [last]
    for pattern, replacement in _LAST_VARIANTS:
        other = pattern.sub(replacement, last.lower())
        if other != last.lower():
            variants.append(other)
    return variants


@dataclass(frozen=True)
class Player:
    nhl_id: int
    first: str
    last: str
    team: str  # abbreviation, e.g. "MIN"
    position: str  # "C", "L", "R", "D", "G"
    number: int | None = None

    @property
    def name(self) -> str:
        return f"{self.first} {self.last}"

    @property
    def label(self) -> str:
        """Autocomplete text: 'Quinn Hughes · MIN · D #43'."""
        number = f" #{self.number}" if self.number is not None else ""
        details = f"{self.position}{number}".strip()
        return " · ".join(x for x in (self.name, self.team, details) if x)


def parse_roster(data: dict[str, Any], team: str) -> list[Player]:
    """Players of one NHL API roster (/roster/<team>/current)."""
    players = []
    for group in ("forwards", "defensemen", "goalies"):
        for raw in data.get(group) or ():
            try:
                players.append(
                    Player(
                        nhl_id=int(raw["id"]),
                        first=raw["firstName"]["default"],
                        last=raw["lastName"]["default"],
                        team=team,
                        position=raw.get("positionCode") or "",
                        number=raw.get("sweaterNumber"),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue  # a malformed entry: skip it, keep the rest
    return players


def _similarity(a: str, b: str) -> float:
    """How alike `a` and `b` are (0-1), or 0 for anything below FUZZY_FLOOR:
    the cheap upper bounds rule most names out before the costly exact ratio."""
    matcher = SequenceMatcher(None, a, b)
    if matcher.real_quick_ratio() < FUZZY_FLOOR or matcher.quick_ratio() < FUZZY_FLOOR:
        return 0.0
    return matcher.ratio()


@dataclass(frozen=True)
class _Entry:
    player: Player
    first: str  # normalized
    last: str
    full: str
    firsts: frozenset[str]  # the first name and its aliases


def _entry(player: Player) -> _Entry:
    first, last = normalize(player.first), normalize(player.last)
    firsts = frozenset({first, *_ALIASES.get(first, ())})
    return _Entry(player, first, last, f"{first} {last}".strip(), firsts)


def _prefix_match(query: list[str], entry: _Entry) -> bool:
    """Each typed word starts the matching name word: "q hughes", "conn mcd",
    "mcdav"; a typed first name may also be an alias ("zach bolduc")."""
    last = entry.last.split()
    if len(query) == 1:
        return any(w.startswith(query[0]) for w in [*entry.first.split(), *last])
    first, rest = query[0], " ".join(query[1:])
    return any(f.startswith(first) for f in entry.firsts) and entry.last.startswith(rest)


def _score(query: str, entry: _Entry) -> float:
    if query == entry.full or any(query == f"{f} {entry.last}" for f in entry.firsts):
        return EXACT
    if query == entry.last:
        return LAST_NAME
    if query in entry.firsts:
        return FIRST_NAME
    words = query.split()
    if _prefix_match(words, entry):
        return PREFIX
    if query in entry.full:
        return CONTAINS
    best = max(
        _similarity(query, entry.full),
        _similarity(query, entry.last),
        *(_similarity(query, f"{f} {entry.last}") for f in entry.firsts),
    )
    return FUZZY_MAX * best if best >= FUZZY_FLOOR else 0


@dataclass(frozen=True)
class Resolution:
    """What a typed name means: one `player`, or several `candidates` (ambiguous
    or only typo matches), or nothing (both empty)."""

    player: Player | None
    candidates: tuple[Player, ...] = ()


class PlayerIndex:
    def __init__(self, players: list[Player] | tuple[Player, ...] = ()) -> None:
        unique = {p.nhl_id: p for p in players}  # a player traded mid-refresh: once
        self.players = tuple(sorted(unique.values(), key=lambda p: (p.last, p.first)))
        self._entries = [_entry(p) for p in self.players]
        self._by_id = {p.nhl_id: p for p in self.players}

    def __len__(self) -> int:
        return len(self.players)

    def get(self, nhl_id: int) -> Player | None:
        return self._by_id.get(nhl_id)

    def scored(self, text: str) -> list[tuple[float, Player]]:
        """(score, player) for every match, best first; only the first
        MAX_QUERY_LENGTH characters of `text` count."""
        query = _query(text)
        if not query:
            return []
        hits = [(s, e.player) for e in self._entries if (s := _score(query, e)) > 0]
        hits.sort(key=lambda h: (-h[0], h[1].last, h[1].first))
        return hits

    def search(self, text: str, limit: int = 25) -> list[Player]:
        return [p for _, p in self.scored(text)[:limit]]

    def resolve(self, text: str, limit: int = 10) -> Resolution:
        """The player `text` names: an autocomplete choice (the NHL id), the one
        best match clearly ahead of the rest, else the candidates to pick from."""
        text = text[:MAX_QUERY_LENGTH]
        # isdecimal, not isdigit: int() refuses digits like "²"
        if text.strip().isdecimal() and (player := self.get(int(text.strip()))):
            return Resolution(player)
        hits = self.scored(text)
        if not hits:
            return Resolution(None)
        top = hits[0][0]
        close = [p for s, p in hits if s >= top - CLEAR_LEAD]
        if len(close) == 1:
            return Resolution(close[0])
        return Resolution(None, tuple(p for _, p in hits[:limit]))


def dumps(players: tuple[Player, ...] | list[Player]) -> str:
    return json.dumps([asdict(p) for p in players], separators=(",", ":"))


def loads(text: str | None) -> list[Player]:
    """Players stored by `dumps`; [] for missing or unreadable data."""
    if not text:
        return []
    try:
        return [Player(**raw) for raw in json.loads(text)]
    except (ValueError, TypeError):
        return []
