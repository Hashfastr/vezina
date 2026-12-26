"""When to fetch odds, and how much quota is left (pure).

Odds are fetched only on game days, around puck drops (the starts of games
not yet started, from the games table):

- Puck drops less than DAY_GAP apart are one game day; within a day, a puck
  drop WAVE_GAP or more after the current wave's first starts a new wave.
- A metered source is called at targets: [odds] refresh_minutes_before_first
  before the day's first puck drop (e.g. 10 h, 2 h and 30 min) and
  refresh_minutes_before_wave before each later wave (e.g. 30 min). A target
  is due once its time has come, until its puck drop, unless a call was made
  since: a failed call counts too, so a failing source is not retried in a
  loop. Targets closer than min_refresh_minutes share one call.
- The free source (cost 0) is refreshed every min_refresh_minutes on game
  days, from the day's first target until its last puck drop.

Budget: a metered source's credits left this month are the configured
requests_per_month minus what was used, where the provider's own count (its
usage headers, the newest call this month) wins over the local sum of costs.
Scheduled refreshes keep `reserve` credits for on-demand ones. Player props
(vezina-bra) keep it too, and spend at most `props_allowance` in 24 hours.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from vezina.odds.cache import Usage

DAY_GAP = timedelta(hours=8)
WAVE_GAP = timedelta(minutes=60)


@dataclass(frozen=True)
class Target:
    at: datetime  # when to fetch
    puck_drop: datetime  # the wave it is for: pointless once that started


def game_days(starts: Iterable[datetime]) -> list[list[datetime]]:
    """Puck drops (sorted, deduplicated) grouped into game days."""
    days: list[list[datetime]] = []
    for start in sorted(set(starts)):
        if days and start - days[-1][-1] < DAY_GAP:
            days[-1].append(start)
        else:
            days.append([start])
    return days


def waves(day: Sequence[datetime]) -> list[datetime]:
    """The first puck drop of each wave of one game day."""
    firsts: list[datetime] = []
    for start in day:
        if not firsts or start - firsts[-1] >= WAVE_GAP:
            firsts.append(start)
    return firsts


def refresh_targets(
    starts: Iterable[datetime], before_first: Sequence[int], before_wave: Sequence[int]
) -> list[Target]:
    """Every scheduled fetch of the coming game days, soonest first."""
    targets: list[Target] = []
    for day in game_days(starts):
        first, *later = waves(day)
        targets += [Target(first - timedelta(minutes=m), first) for m in before_first]
        for wave in later:
            targets += [Target(wave - timedelta(minutes=m), wave) for m in before_wave]
    return sorted(targets, key=lambda t: (t.at, t.puck_drop))


def _rested(last_call: datetime | None, now: datetime, min_gap: timedelta) -> bool:
    return last_call is None or now - last_call >= min_gap


def metered_due(
    targets: Sequence[Target], last_call: datetime | None, now: datetime, min_gap: timedelta
) -> bool:
    """Whether a scheduled call of a metered source is due now."""
    if not _rested(last_call, now, min_gap):
        return False
    return any(
        t.at <= now < t.puck_drop and (last_call is None or last_call < t.at) for t in targets
    )


def free_windows(
    starts: Iterable[datetime], before_first: Sequence[int]
) -> list[tuple[datetime, datetime]]:
    """Each game day's (first target, last puck drop): when the free source refreshes."""
    lead = timedelta(minutes=max(before_first, default=0))
    return [(day[0] - lead, day[-1]) for day in game_days(starts)]


def free_due(
    windows: Sequence[tuple[datetime, datetime]],
    last_call: datetime | None,
    now: datetime,
    min_gap: timedelta,
) -> bool:
    """Whether a scheduled call of the free source is due now."""
    return _rested(last_call, now, min_gap) and any(a <= now < b for a, b in windows)


def next_metered(
    targets: Sequence[Target], last_call: datetime | None, now: datetime, min_gap: timedelta
) -> datetime | None:
    """When the next scheduled call of a metered source is due (`now` if it is)."""
    rest = last_call + min_gap if last_call is not None else now
    for t in targets:
        if t.puck_drop > now and (last_call is None or last_call < t.at):
            at = max(t.at, rest, now)
            if at < t.puck_drop:
                return at
    return None


def next_free(
    windows: Sequence[tuple[datetime, datetime]],
    last_call: datetime | None,
    now: datetime,
    min_gap: timedelta,
) -> datetime | None:
    """When the next scheduled call of the free source is due (`now` if it is)."""
    rest = last_call + min_gap if last_call is not None else now
    for start, end in sorted(windows):
        at = max(start, rest, now)
        if at < end:
            return at
    return None


def credits_left(limit: int, used_locally: int, reported: Usage | None) -> int:
    """Credits left this month: `limit` less the larger of the provider's own
    count of credits used (`reported`, the newest it sent this month) and our
    sum (calls since its report, the key used elsewhere, a recreated cache);
    never more than the provider says remain."""
    used = used_locally
    if reported is not None and reported.used is not None:
        used = max(used, reported.used)
    left = limit - used
    if reported is not None and reported.remaining is not None:
        left = min(left, reported.remaining)
    return max(left, 0)


def budget_allows(left: int, cost: int, reserve: int, *, on_demand: bool) -> bool:
    """Whether a call costing `cost` fits: scheduled calls keep `reserve`."""
    return left - cost >= (0 if on_demand else reserve)


def month_end(now: datetime) -> datetime:
    """The start of the next UTC month (when the credits reset)."""
    first = now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first + timedelta(days=32)).replace(day=1)


def days_left(now: datetime) -> int:
    """Days left in `now`'s UTC month, today included."""
    return max(1, math.ceil((month_end(now) - now) / timedelta(days=1)))


def props_allowance(per_day: int, left: int, reserve: int, days: int) -> int:
    """Credits player props may spend in 24 hours: `per_day` ([odds]
    props_credits_per_day), or the month's credits `left` less the `reserve`
    shared evenly over its `days` left (today included), whichever is less:
    a busy night can't spend what the rest of the month needs."""
    return max(0, min(per_day, (left - reserve) // max(days, 1)))
