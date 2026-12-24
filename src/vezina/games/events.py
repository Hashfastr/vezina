"""Live game events: turn NHL play-by-play into the few plays worth posting.

Everything here is pure except `latest_gif`, which reads the `team_gifs` table.

Rules (kept deliberately simple):
- Only goals, power-play-producing penalties, period starts and ends and the game end are
  events; every other play type is ignored. Shootout attempts are not posted
  one by one: the game end of a shootout carries the tally (`shootout`).
- A penalty produces a power play when its typeCode is in `POWERPLAY_TYPES`
  and its duration is > 0. Penalties called at the same period/time are
  summed per team: equal minutes are coincidental (no power play); otherwise
  only the first penalty of the team with more minutes is reported. This only
  sees penalties already in the feed, so a coincidental partner published on a
  later poll can still let one power play through.
- The NHL publishes plays early and fixes them later: goals before their
  assists, penalties as a bare "minor" before the infraction, sometimes the
  same play again under a new eventId and sortOrder. Posted goals and power
  plays are tracked by a content `fingerprint` (goal: period + resulting
  score; power play: period + penalized team + time); a republished play edits
  the existing message when its `signature` changed, and a power play later
  cancelled by a coincidental penalty is marked as offsetting (`offsetting`).
  The score in a goal fingerprint shifts when an earlier goal is overturned
  and the NHL renumbers the later ones, and a corrected penalty time changes a
  power-play fingerprint, so `rekey` first matches posts to the feed by
  identity (goal: scorer and time; power play: penalized team and player) and
  moves posts whose event's fingerprint changed. The feed can hold both copies
  of a republished play for a while: `tracked` keeps the last one published
  (highest sort order), so a message isn't edited back and forth between them.
  Period starts, period ends and the game end are posted once: their
  fingerprint (`start:<period>`, `end:<period>`, `game-end`) skips a republish.
- The NHL also publishes plays under provisional sort orders far above the
  rest (9000+, seen in every shootout) and renumbers them later, which leaves
  the cursor above every later play. `rebase` moves the cursor back to the
  last announced play when the feed falls that far below it; fingerprints keep
  what was already posted from being posted again.
- A play the NHL publishes malformed (a goal with no periodDescriptor) is
  skipped by the parser (`PlayByPlay.skipped`). `plan` keeps the cursor below
  it (`hold`), so once a later poll's republish parses, the play is planned
  and posted; events after it are posted meanwhile and come back as repeats
  (fingerprints: edited if changed, never reposted). The caller bounds how long
  a play that stays malformed holds the cursor (cogs.live.SKIPPED_HOLD_POLLS).
- Catch-up: when more than `MAX_EVENTS_PER_TICK` events are pending at once
  (bot restarted mid-game, or first poll of a finished game), `plan` keeps only
  goals and the game end and adds one `CatchingUp` summary in front.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from vezina.db import Database
from vezina.nhl.models import FINAL_STATES, Play, PlayByPlay

# Canonical event keys.
GOAL = "goal"
POWERPLAY = "powerplay"
PERIOD_START = "period_start"
PERIOD_END = "period_end"
WIN = "win"
# Events posted with a GIF; these are the keys team_gifs.event may hold.
GIF_EVENT_KEYS: tuple[str, ...] = (GOAL, POWERPLAY, WIN)

# Built-in GIFs (local files, uploaded as attachments) used when a team has no
# approved GIF for the event; an event missing here falls back to
# games.placeholder_gif.
GIF_DIR = Path(__file__).parent / "data"
DEFAULT_GIFS: dict[str, str] = {
    GOAL: str(GIF_DIR / "goal.gif"),
    POWERPLAY: str(GIF_DIR / "powerplay.gif"),
    WIN: str(GIF_DIR / "win.gif"),
}

# descKeys the NHL uses before it publishes the actual infraction.
GENERIC_PENALTIES = frozenset(
    {"minor", "major", "misconduct", "bench minor", "game misconduct", "match", "penalty"}
)
POWERPLAY_TYPES = frozenset({"MIN", "BEN", "MAJ", "MAT"})  # minor, bench minor, major, match
MAX_EVENTS_PER_TICK = 6
# A cursor this far above the feed's last play means the NHL renumbered plays
# it had published under provisional sort orders (9000+); ordinary republishes
# shift sort orders by a few.
RENUMBER_GAP = 100
# Shootout play types that are attempts (a saved shot is "shot-on-goal").
SHOOTOUT_ATTEMPTS = frozenset({"goal", "shot-on-goal", "missed-shot", "failed-shot-attempt"})


@dataclass(frozen=True)
class Score:
    away: str
    home: str
    away_goals: int
    home_goals: int

    def __str__(self) -> str:
        return f"{self.away} {self.away_goals} - {self.home_goals} {self.home}"

    @property
    def leader(self) -> str | None:
        if self.away_goals == self.home_goals:
            return None
        return self.away if self.away_goals > self.home_goals else self.home


@dataclass(frozen=True)
class Goal:
    sort_order: int
    team: str
    scorer: str
    scorer_total: int | None  # season goal count including this one
    assists: tuple[str, ...]
    score: Score
    period: int
    period_type: str
    time: str
    strength: str  # PP, SH or EV
    key = GOAL

    @property
    def fingerprint(self) -> str:
        """Identity that survives the NHL republishing the play (new eventId,
        sortOrder or corrected time): the score it produced, in its period."""
        return f"goal:{self.period}:{self.score.away_goals}-{self.score.home_goals}"

    @property
    def signature(self) -> str:
        """The parts the NHL fills in or corrects after first publishing a goal."""
        parts = [self.scorer, str(self.scorer_total or ""), self.strength, self.time]
        return "|".join([*parts, *self.assists])


@dataclass(frozen=True)
class PowerPlay:
    sort_order: int
    team: str  # team gaining the power play
    penalized_team: str
    penalty: str  # e.g. "Hooking"
    minutes: int
    player: str | None
    period: int
    period_type: str
    time: str
    key = POWERPLAY

    @property
    def detailed(self) -> bool:
        """False while the NHL only says "minor"/"major" (it fills the reason in later)."""
        return self.penalty.lower() not in GENERIC_PENALTIES

    @property
    def fingerprint(self) -> str:
        """Identity that survives a republish: who was penalized, when."""
        return f"pp:{self.period}:{self.penalized_team}:{self.time}"

    @property
    def signature(self) -> str:
        return "|".join([self.team, self.penalty, str(self.minutes), self.player or ""])


@dataclass(frozen=True)
class PeriodStart:
    sort_order: int
    period: int
    period_type: str
    score: Score
    key = PERIOD_START

    @property
    def team(self) -> str | None:
        return self.score.leader

    @property
    def fingerprint(self) -> str:
        return f"start:{self.period}"


@dataclass(frozen=True)
class PeriodEnd:
    sort_order: int
    period: int
    period_type: str
    score: Score
    key = PERIOD_END

    @property
    def team(self) -> str | None:
        return self.score.leader

    @property
    def fingerprint(self) -> str:
        return f"end:{self.period}"


@dataclass(frozen=True)
class Attempt:
    """One shootout attempt."""

    team: str
    shooter: str
    outcome: str  # "goal", "saved" or how it missed ("wide right", "missed")

    @property
    def scored(self) -> bool:
        return self.outcome == "goal"


@dataclass(frozen=True)
class GameEnd:
    sort_order: int
    winner: str | None
    score: Score
    decided_in: str  # REG, OT or SO
    shootout: tuple[Attempt, ...] = ()  # in shooting order; empty unless decided_in is SO
    key = WIN

    @property
    def team(self) -> str | None:
        return self.winner

    @property
    def fingerprint(self) -> str:
        return "game-end"


@dataclass(frozen=True)
class CatchingUp:
    """Summary posted instead of a flood of old events."""

    skipped: int
    score: Score


GameEvent = Goal | PowerPlay | PeriodStart | PeriodEnd | GameEnd


@dataclass(frozen=True)
class Plan:
    """What the live handler should post this tick."""

    catch_up: CatchingUp | None
    events: tuple[GameEvent, ...]
    through: int  # last_sort_order to persist once everything is posted
    # sort order of the last planned play when `through` is held below a skipped
    # (malformed) play; None when it is `through`
    reach: int | None = None

    @property
    def planned(self) -> int:
        """The last sort order this plan covers (a catch-up's filter reaches it)."""
        return self.through if self.reach is None else self.reach


def new_plays(pbp: PlayByPlay, last_sort_order: int) -> list[Play]:
    """Plays after `last_sort_order`, in sort order."""
    return [p for p in pbp.plays if p.sort_order > last_sort_order]


def missed(pbp: PlayByPlay, last_sort_order: int, posted: Collection[str]) -> list[GameEvent]:
    """Goals, period / game ends (and a shootout start) the cursor already
    passed but that were never announced.

    The NHL sometimes inserts a play below sort orders it already published (the
    period end shows up after the next stoppage or faceoff), so `new_plays` never
    sees it and the intermission goes unannounced. Only what is still current is
    recovered: the end of the period whose intermission is running, and the game
    end once the game is final; older gaps stay skipped like a catch-up.
    Goals are always recovered: every goal is announced (a catch-up keeps them),
    so a goal with no post is one the NHL made a goal (or gave its team) only
    after the cursor passed its sort order (COL@NYR 2026020470, vezina-n3j).
    Callers rekey posts first, so a renumbered goal isn't posted twice.
    """
    clock = pbp.clock
    found: list[GameEvent] = []
    seen: set[str] = set()
    for play in pbp.plays:
        if play.sort_order > last_sort_order:
            break
        if play.type == "goal":
            pass
        elif play.type == "period-end":
            current = clock is not None and clock.in_intermission and play.period == clock.period
            if not current:
                continue
        elif play.type == "period-start" and play.period_type == "SO":
            # shootout attempts come first under provisional sort orders (see
            # rebase), so its start lands below them; recover it while it runs
            if not (pbp.state not in FINAL_STATES and clock and clock.period_type == "SO"):
                continue
        elif not (play.type == "game-end" and pbp.state in FINAL_STATES):
            continue
        event = classify(play, pbp)
        if event is None:
            continue
        fingerprint: str = event.fingerprint
        if fingerprint not in posted and fingerprint not in seen:  # a republish: once
            seen.add(fingerprint)
            found.append(event)
    return found


def score_at(pbp: PlayByPlay, sort_order: int) -> Score:
    """Score after the last non-shootout goal at or before `sort_order`."""
    away = home = 0
    for p in pbp.plays:
        if p.sort_order > sort_order:
            break
        if p.type == "goal" and p.period_type != "SO":
            away, home = p.details.get("awayScore", away), p.details.get("homeScore", home)
    return Score(pbp.away.abbrev, pbp.home.abbrev, away, home)


def strength(play: Play, pbp: PlayByPlay) -> str:
    """PP/SH/EV for the play's team from situationCode (away goalie, away skaters,
    home skaters, home goalie). Goalies count: a pulled goalie's extra attacker
    (0651) or an empty-net goal against it is even strength, as the NHL scores
    it; only penalties make the players on the ice differ."""
    code = play.situation_code
    if len(code) != 4 or not code.isdigit():
        return "EV"
    away, home = int(code[0]) + int(code[1]), int(code[2]) + int(code[3])
    ours, theirs = (away, home) if play.team_id == pbp.away.id else (home, away)
    if ours > theirs:
        return "PP"
    return "SH" if ours < theirs else "EV"


def _name(pbp: PlayByPlay, player_id: int | None) -> str | None:
    return pbp.players.get(player_id) if player_id else None


def _goal(play: Play, pbp: PlayByPlay) -> Goal | None:
    team = pbp.team_abbrev(play.team_id)
    if team is None or play.period_type == "SO":
        return None
    d = play.details
    assists = tuple(
        n for n in (_name(pbp, d.get("assist1PlayerId")), _name(pbp, d.get("assist2PlayerId"))) if n
    )
    return Goal(
        sort_order=play.sort_order,
        team=team,
        scorer=_name(pbp, d.get("scoringPlayerId")) or "Unknown",
        scorer_total=d.get("scoringPlayerTotal"),
        assists=assists,
        score=Score(pbp.away.abbrev, pbp.home.abbrev, d.get("awayScore", 0), d.get("homeScore", 0)),
        period=play.period,
        period_type=play.period_type,
        time=play.time_in_period,
        strength=strength(play, pbp),
    )


def _gives_powerplay(play: Play) -> bool:
    return (
        play.type == "penalty"
        and play.details.get("typeCode") in POWERPLAY_TYPES
        and (play.details.get("duration") or 0) > 0
    )


def _powerplay(play: Play, pbp: PlayByPlay) -> PowerPlay | None:
    if not _gives_powerplay(play):
        return None
    penalized = pbp.team_abbrev(play.team_id)
    if penalized is None:
        return None
    same_time = [
        p
        for p in pbp.plays
        if _gives_powerplay(p)
        and p.period == play.period
        and p.time_in_period == play.time_in_period
    ]
    minutes: dict[int | None, int] = {}
    for p in same_time:
        minutes[p.team_id] = minutes.get(p.team_id, 0) + p.details["duration"]
    other = pbp.away.id if play.team_id == pbp.home.id else pbp.home.id
    first_of_team = next(p for p in same_time if p.team_id == play.team_id)
    if minutes[play.team_id] <= minutes.get(other, 0) or first_of_team != play:
        return None
    d = play.details
    return PowerPlay(
        sort_order=play.sort_order,
        team=pbp.team_abbrev(other) or "?",
        penalized_team=penalized,
        penalty=str(d.get("descKey", "penalty")).replace("-", " ").capitalize(),
        minutes=d["duration"],
        player=_name(pbp, d.get("committedByPlayerId") or d.get("servedByPlayerId")),
        period=play.period,
        period_type=play.period_type,
        time=play.time_in_period,
    )


def shootout(pbp: PlayByPlay) -> tuple[Attempt, ...]:
    """The shootout attempts in the feed, in shooting order."""
    attempts = []
    for p in pbp.plays:
        team = pbp.team_abbrev(p.team_id)
        if p.period_type != "SO" or p.type not in SHOOTOUT_ATTEMPTS or team is None:
            continue
        d = p.details
        shooter = _name(pbp, d.get("scoringPlayerId") or d.get("shootingPlayerId")) or "Unknown"
        if p.type == "goal":
            outcome = "goal"
        elif p.type == "shot-on-goal":
            outcome = "saved"
        else:
            outcome = str(d.get("reason") or "missed").replace("-", " ")
        attempts.append(Attempt(team, shooter, outcome))
    return tuple(attempts)


def _game_end(play: Play, pbp: PlayByPlay) -> GameEnd:
    score = Score(pbp.away.abbrev, pbp.home.abbrev, pbp.away.score, pbp.home.score)
    tally = shootout(pbp) if play.period_type == "SO" else ()
    return GameEnd(play.sort_order, score.leader, score, play.period_type, tally)


def classify(play: Play, pbp: PlayByPlay) -> GameEvent | None:
    """The event a play represents, or None for plays that are not posted."""
    match play.type:
        case "goal":
            return _goal(play, pbp)
        case "penalty":
            return _powerplay(play, pbp)
        case "period-start":
            return PeriodStart(
                play.sort_order, play.period, play.period_type, score_at(pbp, play.sort_order)
            )
        case "period-end" if play.period_type != "SO":
            return PeriodEnd(
                play.sort_order, play.period, play.period_type, score_at(pbp, play.sort_order)
            )
        case "game-end":
            return _game_end(play, pbp)
    return None


Tracked = Goal | PowerPlay  # events whose messages are edited when the feed changes
Once = PeriodStart | PeriodEnd | GameEnd  # posted once; a republish is skipped


def tracked(pbp: PlayByPlay, through: int | None = None) -> list[Tracked]:
    """Goals and power plays at or before sort order `through` (already handled),
    or in the whole feed when `through` is None, in feed order. One per
    fingerprint: of a play the feed holds twice (an old copy and its republish,
    say without and with assists), the last one wins, as in `rekey`."""
    plays = pbp.plays if through is None else (p for p in pbp.plays if p.sort_order <= through)
    latest: dict[str, Tracked] = {}
    for play in plays:
        event = classify(play, pbp)
        if isinstance(event, Goal | PowerPlay):
            latest.pop(event.fingerprint, None)  # re-inserted: keeps the feed order
            latest[event.fingerprint] = event
    return list(latest.values())


def penalty_present(pbp: PlayByPlay, fingerprint: str) -> bool:
    """A power-play-producing penalty is in the feed at this power-play fingerprint's
    period, time and penalized team (whether or not it still gives a power play)."""
    kind, period, team, time = [*fingerprint.split(":", 3), "", "", ""][:4]
    return kind == "pp" and any(
        _gives_powerplay(p)
        and str(p.period) == period
        and p.time_in_period == time
        and pbp.team_abbrev(p.team_id) == team
        for p in pbp.plays
    )


def offsetting(pbp: PlayByPlay, fingerprint: str, current: Collection[str]) -> bool:
    """A posted power play (by fingerprint) that the feed no longer supports while
    its penalty is still there: a coincidental penalty was added later.
    `current` is the fingerprints of `tracked(pbp)`, computed once per poll by the
    caller (recomputing it per posted power play made each poll quadratic)."""
    return fingerprint not in current and penalty_present(pbp, fingerprint)


@dataclass(frozen=True)
class Rekey:
    """Posted goals / power plays whose event now has another fingerprint."""

    moves: dict[str, str] = field(default_factory=dict)  # post key -> new fingerprint
    # goal posts whose fingerprint (score) a different goal now has: overturned
    displaced: tuple[str, ...] = ()


def _period(key: str) -> str:
    return key.split(":", 2)[1] if key.count(":") >= 2 else ""


def _goal_identity(signature: str) -> tuple[str, str] | None:
    """(scorer, time) from a Goal.signature; None for a status signature."""
    parts = signature.split("|")
    return (parts[0], parts[3]) if len(parts) >= 4 and parts[0] else None


def _pp_player(signature: str) -> str | None:
    parts = signature.split("|")
    return (parts[3] or None) if len(parts) == 4 else None


def rekey(pbp: PlayByPlay, events: Sequence[Tracked], posts: Mapping[str, str]) -> Rekey:
    """Match posted messages (`posts`: active fingerprint key -> signature) to the
    feed's goals and power plays (`events`, usually `tracked(pbp)`) and say which
    posts must move to a new fingerprint.

    Goals match, in order: same period, scorer and time; else the only post and
    the only feed goal of that scorer in the period; else the same fingerprint
    (score), which covers a republish correcting the scorer. So when an earlier
    goal is overturned and the NHL renumbers a later one to its score, the later
    post follows its goal and the overturned one is `displaced`.
    Power plays match by fingerprint; else a post whose penalty left the feed
    moves to the only feed power play of the same period, penalized team and
    player (a corrected penalty time).
    """
    feed: dict[str, Tracked] = {e.fingerprint: e for e in events}  # a republish: last wins
    claims: dict[str, str] = {}  # post key -> fingerprint

    def free_posts(prefix: str) -> list[str]:
        return [k for k in posts if k.startswith(prefix) and k not in claims]

    def free(fp: str) -> bool:
        return fp not in claims.values()

    def free_goals() -> list[Goal]:
        return [e for fp, e in feed.items() if isinstance(e, Goal) and free(fp)]

    def free_pps() -> list[PowerPlay]:
        return [e for fp, e in feed.items() if isinstance(e, PowerPlay) and free(fp)]

    def scorer_of(key: str) -> str | None:
        ident = _goal_identity(posts[key])
        return ident[0] if ident else None

    for g in free_goals():
        for key in free_posts("goal:"):
            if _period(key) == str(g.period) and _goal_identity(posts[key]) == (g.scorer, g.time):
                claims[key] = g.fingerprint
                break
    for g in free_goals():
        if not free(g.fingerprint):
            continue
        period = str(g.period)
        keys = [k for k in free_posts("goal:") if _period(k) == period and scorer_of(k) == g.scorer]
        rivals = [e for e in free_goals() if e.period == g.period and e.scorer == g.scorer]
        if len(keys) == 1 and len(rivals) == 1:
            claims[keys[0]] = g.fingerprint
    for e in [*free_goals(), *free_pps()]:
        if e.fingerprint in posts and e.fingerprint not in claims:
            claims[e.fingerprint] = e.fingerprint
    for key in free_posts("pp:"):
        player = _pp_player(posts[key])
        if player is None or penalty_present(pbp, key):
            continue  # a status post, or the penalty is still there (offsetting)
        _, period, team, _ = key.split(":", 3)
        same = [
            e
            for e in free_pps()
            if str(e.period) == period and e.penalized_team == team and e.player == player
        ]
        if len(same) == 1:
            claims[key] = same[0].fingerprint
    moves = {k: fp for k, fp in claims.items() if k != fp}
    displaced = tuple(fp for fp in moves.values() if fp in posts and fp not in claims)
    return Rekey(moves, displaced)


def rebase(pbp: PlayByPlay, last_sort_order: int, posted: Collection[str]) -> int:
    """The cursor to plan from: `last_sort_order`, unless the NHL renumbered
    plays it had published under provisional sort orders and the whole feed now
    sits more than RENUMBER_GAP below the cursor (COL@MIN 2026020408 kept a
    9003 cursor over a feed ending at 851, so the shootout start, result and win
    were never seen). Then it is the sort order of the last play whose event
    was announced (`posted` fingerprints), else the feed's last play (nothing to
    re-announce, so no flood of old events)."""
    if not pbp.plays or pbp.plays[-1].sort_order + RENUMBER_GAP >= last_sort_order:
        return last_sort_order
    anchor = pbp.plays[-1].sort_order
    announced = [
        p.sort_order
        for p in pbp.plays
        if (e := classify(p, pbp)) is not None and e.fingerprint in posted
    ]
    return announced[-1] if announced else anchor


def plan(
    pbp: PlayByPlay,
    last_sort_order: int,
    posted: Collection[str] = (),
    resume_through: int | None = None,
    hold: Collection[int] | None = None,
) -> Plan:
    """Events to post since `last_sort_order`, applying the catch-up rule.

    `posted` holds fingerprints already announced: republished plays come back
    with new sort orders, but they aren't new, so they don't count towards the
    catch-up limit (a bulk republish mid-game must not trigger "Catching up").
    They stay in the plan so the poster can edit or skip them.

    `resume_through` is the `through` of a catch-up whose posting failed part
    way: events up to it stay filtered as that catch-up decided (goals, the game
    end and repeats), with no second summary; only later events are counted anew.
    It is also how a catch-up planned past a held cursor (below) keeps its filter
    on the next polls: pass the previous `Plan.planned`.

    `hold` holds sort orders of plays skipped as malformed (default: all of
    `pbp.skipped`): `through` stays below the first one after the cursor, so the
    play is planned again once it parses. Events after it are still planned now;
    later polls plan them again as repeats.
    """
    late = missed(pbp, last_sort_order, posted)
    plays = new_plays(pbp, last_sort_order)
    if not plays:
        return Plan(None, tuple(late), last_sort_order)
    events = [e for p in plays if (e := classify(p, pbp)) is not None]
    reach = through = plays[-1].sort_order
    held = [s for s in (pbp.skipped if hold is None else hold) if s > last_sort_order]
    if held and min(held) <= through:
        through = min(held) - 1  # >= last_sort_order
    else:
        reach = None

    def repeat(e: GameEvent) -> bool:
        return getattr(e, "fingerprint", None) in posted

    def keep(e: GameEvent) -> bool:  # what a catch-up still posts
        return isinstance(e, Goal | GameEnd) or repeat(e)

    resumed: list[GameEvent] = []
    if resume_through is not None and resume_through > last_sort_order:
        resumed = [e for e in events if e.sort_order <= resume_through and keep(e)]
        events = [e for e in events if e.sort_order > resume_through]
    fresh = [e for e in events if not repeat(e)]
    if len(fresh) <= MAX_EVENTS_PER_TICK:
        return Plan(None, (*late, *resumed, *events), through, reach)
    kept = tuple(e for e in events if keep(e))
    skipped = sum(1 for e in fresh if not isinstance(e, Goal | GameEnd))
    summary = CatchingUp(skipped, score_at(pbp, plays[-1].sort_order))
    return Plan(summary, (*late, *resumed, *kept), through, reach)


async def latest_gif(db: Database, team: str | None, event_key: str, placeholder: str) -> str:
    """The team's approved GIF for `event_key`, else the built-in default, else
    `placeholder`. Returns a URL or a local file path (see services.gifs)."""
    default = DEFAULT_GIFS.get(event_key, placeholder)
    if team is None:
        return default
    row = await db.fetchone(
        "SELECT url FROM team_gifs WHERE team = ? AND event = ?", (team, event_key)
    )
    return row["url"] if row else default
