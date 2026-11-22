"""Typed views over NHL API JSON. Parsers only keep fields the bot uses."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

# gameState values from the API, in lifecycle order.
PRE_GAME_STATES = frozenset({"FUT", "PRE"})
LIVE_STATES = frozenset({"LIVE", "CRIT"})
FINAL_STATES = frozenset({"FINAL", "OFF"})


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


@dataclass(frozen=True)
class ScheduledGame:
    id: int
    away: str
    home: str
    start_utc: datetime
    state: str
    schedule_state: str = "OK"  # gameScheduleState: anything else = postponed/suspended

    @property
    def postponed(self) -> bool:
        return self.schedule_state != "OK"

    @classmethod
    def from_api(cls, g: dict[str, Any]) -> ScheduledGame:
        return cls(
            id=g["id"],
            away=g["awayTeam"]["abbrev"],
            home=g["homeTeam"]["abbrev"],
            start_utc=_dt(g["startTimeUTC"]),
            state=g["gameState"],
            schedule_state=g.get("gameScheduleState", "OK"),
        )


def parse_schedule(data: dict[str, Any]) -> list[ScheduledGame]:
    """Flatten a /schedule response into games (all days in the week)."""
    return [ScheduledGame.from_api(g) for day in data["gameWeek"] for g in day["games"]]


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
    return [StandingRow.from_api(s) for s in data["standings"]]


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
    event_id: int | None = None  # stable across feed updates (sortOrder may not be)

    @classmethod
    def from_api(cls, p: dict[str, Any]) -> Play:
        details = p.get("details", {})
        return cls(
            sort_order=p["sortOrder"],
            type=p["typeDescKey"],
            period=p["periodDescriptor"]["number"],
            time_in_period=p.get("timeInPeriod", ""),
            team_id=details.get("eventOwnerTeamId"),
            details=details,
            period_type=p["periodDescriptor"].get("periodType", "REG"),
            situation_code=p.get("situationCode", ""),
            event_id=p.get("eventId"),
        )


@dataclass(frozen=True)
class GameTeam:
    id: int
    abbrev: str
    score: int
    sog: int

    @classmethod
    def from_api(cls, t: dict[str, Any]) -> GameTeam:
        return cls(t["id"], t["abbrev"], t.get("score", 0), t.get("sog", 0))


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

    @classmethod
    def from_api(cls, d: dict[str, Any]) -> PlayByPlay:
        players = {
            r["playerId"]: f"{r['firstName']['default']} {r['lastName']['default']}"
            for r in d.get("rosterSpots", [])
        }
        return cls(
            game_id=d["id"],
            state=d["gameState"],
            away=GameTeam.from_api(d["awayTeam"]),
            home=GameTeam.from_api(d["homeTeam"]),
            plays=tuple(sorted((Play.from_api(p) for p in d["plays"]), key=lambda p: p.sort_order)),
            players=players,
            clock=GameClock.from_api(d),
            start_utc=_dt(d["startTimeUTC"]) if d.get("startTimeUTC") else None,
        )

    def team_abbrev(self, team_id: int | None) -> str | None:
        if team_id is None:
            return None
        return {self.away.id: self.away.abbrev, self.home.id: self.home.abbrev}.get(team_id)


def _name(d: dict[str, Any]) -> str:
    return d.get("name", {}).get("default", "")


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

    @classmethod
    def from_api(cls, s: dict[str, Any]) -> Star:
        return cls(
            star=s["star"],
            name=_name(s),
            team=s.get("teamAbbrev", ""),
            position=s.get("position", ""),
            goals=s.get("goals", 0),
            assists=s.get("assists", 0),
            save_pct=s.get("savePctg"),
        )


def parse_three_stars(landing: dict[str, Any]) -> list[Star]:
    """Three stars in order; empty until the NHL publishes them after the game."""
    stars = landing.get("summary", {}).get("threeStars") or []
    return sorted((Star.from_api(s) for s in stars), key=lambda s: s.star)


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


def parse_goalies(boxscore: dict[str, Any]) -> list[GoalieLine]:
    """Goalies who played, away team first."""
    stats = boxscore.get("playerByGameStats", {})
    lines = []
    for side in ("awayTeam", "homeTeam"):
        team = boxscore.get(side, {}).get("abbrev", "")
        for g in stats.get(side, {}).get("goalies", []):
            line = GoalieLine(
                team=team,
                name=_name(g),
                saves=g.get("saves", 0),
                shots_against=g.get("shotsAgainst", 0),
                save_pct=g.get("savePctg"),
                goals_against=g.get("goalsAgainst", 0),
                toi=g.get("toi", ""),
                decision=g.get("decision"),
            )
            if line.played:
                lines.append(line)
    return lines
