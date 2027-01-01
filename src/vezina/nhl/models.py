"""Typed views over NHL API JSON. Parsers only keep fields the bot uses."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any

log = logging.getLogger(__name__)

# gameState values from the API, in lifecycle order.
PRE_GAME_STATES = frozenset({"FUT", "PRE"})
LIVE_STATES = frozenset({"LIVE", "CRIT"})
FINAL_STATES = frozenset({"FINAL", "OFF"})
# gameType values from the API: 1 preseason, 2 regular season, 3 playoffs (4 all-star).
# The standings (games_played, points) count regular-season games only.
REGULAR_SEASON = 2


def _dt(s: str) -> datetime:
    """An API timestamp, as aware UTC (stored and compared as UTC ISO strings)."""
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def _parse_each[T](
    items: Iterable[Any],
    parse: Callable[[Any], T],
    what: str,
    skipped: Callable[[Any], None] | None = None,
) -> list[T]:
    """`parse` applied to each item; one the API sent malformed (a missing key, a
    null) is logged and skipped (and handed to `skipped`) instead of failing the
    whole response."""
    parsed = []
    for item in items:
        try:
            parsed.append(parse(item))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            log.warning("skipping malformed NHL %s: %r", what, exc)
            if skipped is not None:
                skipped(item)
    return parsed


def _default(d: Any, fallback: str = "") -> str:
    """The 'default' text of a localised API name ({"default": "Aho"})."""
    return d.get("default", fallback) if isinstance(d, dict) else fallback


@dataclass(frozen=True)
class ScheduledGame:
    id: int
    away: str
    home: str
    start_utc: datetime
    state: str
    schedule_state: str = "OK"  # gameScheduleState: anything else = postponed/suspended
    # Extras of the schedule endpoints (games.sched_events): kept out of
    # equality and hashing, so games compare by what they always had.
    venue: str = field(default="", compare=False)
    neutral_site: bool = field(default=False, compare=False)
    # the raw tvBroadcasts objects (games.render.broadcast_rows reads them)
    broadcasts: tuple[dict[str, Any], ...] = field(default=(), compare=False)
    game_type: int | None = field(default=None, compare=False)  # gameType; None: not sent

    @property
    def postponed(self) -> bool:
        return self.schedule_state != "OK"

    @classmethod
    def from_api(cls, g: dict[str, Any]) -> ScheduledGame:
        game_type = g.get("gameType")
        return cls(
            id=g["id"],
            away=g["awayTeam"]["abbrev"],
            home=g["homeTeam"]["abbrev"],
            start_utc=_dt(g["startTimeUTC"]),
            state=g["gameState"],
            schedule_state=g.get("gameScheduleState") or "OK",
            venue=_default(g.get("venue")),
            neutral_site=g.get("neutralSite") is True,
            broadcasts=tuple(b for b in g.get("tvBroadcasts") or () if isinstance(b, dict)),
            game_type=game_type if isinstance(game_type, int) else None,
        )


def parse_games(games: Iterable[dict[str, Any]] | None) -> list[ScheduledGame]:
    """Games from a schedule's game list; malformed ones are skipped."""
    return _parse_each(games or (), ScheduledGame.from_api, "game")


def parse_schedule(data: dict[str, Any]) -> list[ScheduledGame]:
    """Flatten a /schedule response into games (all days in the week)."""
    return parse_games(g for day in data.get("gameWeek") or () for g in day.get("games") or ())


@dataclass(frozen=True)
class StandingRow:
    abbrev: str
    division: str
    conference: str
    games_played: int
    wins: int
    losses: int
    ot_losses: int
    points: int
    point_pct: float
    division_rank: int
    l10: str  # "W-L-OTL"
    streak: str  # e.g. "W5"

    @classmethod
    def from_api(cls, s: dict[str, Any]) -> StandingRow:
        return cls(
            abbrev=s["teamAbbrev"]["default"],
            division=s["divisionName"],
            conference=s["conferenceName"],
            games_played=s["gamesPlayed"],
            wins=s["wins"],
            losses=s["losses"],
            ot_losses=s["otLosses"],
            points=s["points"],
            point_pct=s["pointPctg"],
            division_rank=s["divisionSequence"],
            l10=f"{s['l10Wins']}-{s['l10Losses']}-{s['l10OtLosses']}",
            streak=f"{s.get('streakCode', '')}{s.get('streakCount', '')}",
        )

    @property
    def record(self) -> str:
        return f"{self.wins}-{self.losses}-{self.ot_losses}"


def parse_standings(data: dict[str, Any]) -> list[StandingRow]:
    """Standings rows; a malformed one is skipped (the stocks game reprices only
    from standings listing every team, see cogs.stocks.Stocks.reprice)."""
    return _parse_each(data["standings"], StandingRow.from_api, "standings row")


@dataclass(frozen=True)
class Play:
    sort_order: int
    type: str  # typeDescKey: goal, penalty, period-end, game-end, ...
    period: int
    time_in_period: str
    team_id: int | None
    details: dict[str, Any] = field(default_factory=dict)
    period_type: str = "REG"  # REG, OT or SO
    situation_code: str = ""  # away goalie, away skaters, home skaters, home goalie

    @classmethod
    def from_api(cls, p: dict[str, Any]) -> Play:
        details = p.get("details") or {}
        return cls(
            sort_order=int(p["sortOrder"]),  # a null one is malformed: skipped
            type=p["typeDescKey"],
            period=p["periodDescriptor"]["number"],
            time_in_period=p.get("timeInPeriod", ""),
            team_id=details.get("eventOwnerTeamId"),
            details=details,
            period_type=p["periodDescriptor"].get("periodType", "REG"),
            situation_code=p.get("situationCode", ""),
        )


def _sort_order(p: Any) -> int | None:
    """A raw play's sortOrder, or None when it can't be read."""
    try:
        return int(p["sortOrder"])
    except (KeyError, TypeError, ValueError):
        return None


@dataclass(frozen=True)
class GameTeam:
    id: int
    abbrev: str
    score: int
    sog: int

    @classmethod
    def from_api(cls, t: dict[str, Any]) -> GameTeam:
        return cls(t["id"], t["abbrev"], t.get("score") or 0, t.get("sog") or 0)


def parse_clock(text: str) -> int | None:
    """A clock's "mm:ss" ("12:34") in seconds (754); None if unparseable."""
    mins, _, secs = text.partition(":")
    if not (mins.isdigit() and secs.isdigit()):
        return None
    return int(mins) * 60 + int(secs)


@dataclass(frozen=True)
class GameClock:
    """Where a game is: period and clock. Absent before puck drop."""

    period: int
    period_type: str  # REG, OT, SO
    time_remaining: str  # "12:34"
    running: bool
    in_intermission: bool

    @classmethod
    def from_api(cls, d: dict[str, Any]) -> GameClock | None:
        period, clock = d.get("periodDescriptor"), d.get("clock")
        if not period or not clock or "number" not in period:
            return None
        return cls(
            period=period["number"],
            period_type=period.get("periodType", "REG"),
            time_remaining=clock.get("timeRemaining", ""),
            running=bool(clock.get("running")),
            in_intermission=bool(clock.get("inIntermission")),
        )


@dataclass(frozen=True)
class PlayByPlay:
    game_id: int
    state: str
    away: GameTeam
    home: GameTeam
    plays: tuple[Play, ...]
    players: dict[int, str]  # playerId -> "First Last"
    clock: GameClock | None = None
    start_utc: datetime | None = None
    # sort orders of plays skipped as malformed (only those whose sortOrder could
    # be read): the live cursor holds below them until the NHL fixes the play
    # (see games.events.plan)
    skipped: tuple[int, ...] = ()

    @classmethod
    def from_api(cls, d: dict[str, Any]) -> PlayByPlay:
        players = {
            r["playerId"]: f"{_default(r.get('firstName'))} {_default(r.get('lastName'))}".strip()
            for r in d.get("rosterSpots") or ()
            if isinstance(r, dict) and "playerId" in r
        }
        # before puck drop "plays" is empty; a malformed play is skipped, not fatal
        skipped: list[int] = []

        def skip(p: Any) -> None:
            order = _sort_order(p)
            if order is None:
                log.warning("malformed NHL play has no readable sortOrder; dropped")
            else:
                skipped.append(order)

        plays = _parse_each(d.get("plays") or (), Play.from_api, "play", skip)
        return cls(
            game_id=d["id"],
            state=d["gameState"],
            away=GameTeam.from_api(d["awayTeam"]),
            home=GameTeam.from_api(d["homeTeam"]),
            plays=tuple(sorted(plays, key=lambda p: p.sort_order)),
            players=players,
            clock=GameClock.from_api(d),
            start_utc=_dt(d["startTimeUTC"]) if d.get("startTimeUTC") else None,
            skipped=tuple(sorted(set(skipped))),
        )

    def team_abbrev(self, team_id: int | None) -> str | None:
        if team_id is None:
            return None
        return {self.away.id: self.away.abbrev, self.home.id: self.home.abbrev}.get(team_id)


def _name(d: dict[str, Any]) -> str:
    return _default(d.get("name"))


@dataclass(frozen=True)
class Star:
    """One of the three stars (landing `summary.threeStars`)."""

    star: int
    name: str
    team: str
    position: str  # C, L, R, D, G
    goals: int
    assists: int
    save_pct: float | None  # goalies only
    player_id: int | None = None
    headshot: str = ""  # the NHL's photo URL (assets.nhle.com/mugs/...)

    @classmethod
    def from_api(cls, s: dict[str, Any]) -> Star:
        player_id = s.get("playerId")
        headshot = s.get("headshot")
        return cls(
            star=s["star"],
            name=_name(s),
            team=s.get("teamAbbrev", ""),
            position=s.get("position", ""),
            goals=s.get("goals") or 0,
            assists=s.get("assists") or 0,
            save_pct=s.get("savePctg"),
            player_id=player_id if isinstance(player_id, int) else None,
            headshot=headshot if isinstance(headshot, str) else "",
        )


def parse_three_stars(landing: dict[str, Any]) -> list[Star]:
    """Three stars in order; empty until the NHL publishes them after the game."""
    stars = (landing.get("summary") or {}).get("threeStars") or ()
    return sorted(_parse_each(stars, Star.from_api, "star"), key=lambda s: s.star)


@dataclass(frozen=True)
class GoalieLine:
    """A goalie's game from the boxscore."""

    team: str
    name: str
    saves: int
    shots_against: int
    save_pct: float | None
    goals_against: int
    toi: str
    decision: str | None  # W, L, O (OT loss) or None

    @property
    def played(self) -> bool:
        return self.toi not in ("", "00:00")

    @classmethod
    def from_api(cls, team: str, g: dict[str, Any]) -> GoalieLine:
        return cls(
            team=team,
            name=_name(g),
            saves=g.get("saves") or 0,
            shots_against=g.get("shotsAgainst") or 0,
            save_pct=g.get("savePctg"),
            goals_against=g.get("goalsAgainst") or 0,
            toi=g.get("toi") or "",
            decision=g.get("decision"),
        )


def _dict(value: Any) -> dict[str, Any]:
    """`value` if the NHL sent an object there, else empty (a malformed block)."""
    return value if isinstance(value, dict) else {}


def parse_goalies(boxscore: dict[str, Any]) -> list[GoalieLine]:
    """Goalies who played, away team first; a malformed entry is skipped."""
    stats = _dict(boxscore.get("playerByGameStats"))
    lines: list[GoalieLine] = []
    for side in ("awayTeam", "homeTeam"):
        team = _dict(boxscore.get(side)).get("abbrev", "")
        goalies = _dict(stats.get(side)).get("goalies") or ()
        lines += _parse_each(goalies, partial(GoalieLine.from_api, team), "goalie")
    return [line for line in lines if line.played]
