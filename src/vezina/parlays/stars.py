"""The daily Three Stars (vezina-6bg): after each betting day, #the-books
gets one post naming the day's three biggest winners, like the NHL's three
stars of a game. Pure; cogs.parlays posts it from its settlement loop.

- A betting day is an Eastern date (the NHL's schedule days). A bet belongs
  to the day of its last leg's game (`bet_day`): a parlay across two nights
  counts on the second. The debug example games' bets count only with
  [bot] debug on (`of_day`): off, they wait for /bet-void and would hold the
  day back.
- The day is ready (`ready`) once it is over (no bet can join it: bets close
  at puck drop) and every one of its bets is settled, or at the latest the
  next day at POST_BY (noon) Eastern, with what has settled then (the post
  says how many are still open). It is only ever posted while it is
  yesterday (`due_day`): a send that fails is tried again each sweep until
  the next day ends, then the day is dropped; a restart a day late doesn't
  post stale stars.
- The stars (`three_stars`): members by profit on the day's settled bets
  (payout - stake, summed: a lost bet counts its stake against them, a
  refund nothing), only those with profit > 0 and still members. Ties go to
  the bigger single payout (their best bet, the day's won bet paying the
  most), then to the one whose best bet settled first.
- The post (`stars_text`) lists the 1st star first, ⭐⭐⭐, down to the 3rd
  (⭐): a written list reads best from the top, as the NHL's game summaries
  list them (only the arena announces the 3rd star first). Fewer winners,
  fewer lines; none, no post.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from vezina.games.lifecycle import EASTERN
from vezina.parlays import example
from vezina.parlays.rules import OPEN, WON
from vezina.parlays.store import Parlay

POST_BY = time(12)  # the next day's noon, Eastern: the day is posted by then
STARS = 3
STAR_MARKS = ("⭐⭐⭐", "⭐⭐", "⭐")  # 1st, 2nd and 3rd star


@dataclass(frozen=True)
class Star:
    user_id: int
    profit: int  # on the day's settled bets
    best: Parlay  # their won bet of the day paying the most


def bet_day(parlay: Parlay) -> date:
    """The betting day a bet belongs to: its last leg's game's Eastern date."""
    return max(placed.leg.start for placed in parlay.legs).astimezone(EASTERN).date()


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """The day's start and end (UTC): its last legs' games start in between."""
    start = datetime.combine(day, time(), EASTERN)
    end = datetime.combine(day + timedelta(days=1), time(), EASTERN)
    return start.astimezone(UTC), end.astimezone(UTC)


def due_day(now: datetime) -> date:
    """The one day whose Three Stars may be posted at `now`: yesterday, Eastern."""
    return now.astimezone(EASTERN).date() - timedelta(days=1)


def post_by(day: date) -> datetime:
    """When the day is posted at the latest, settled or not (UTC)."""
    return datetime.combine(day + timedelta(days=1), POST_BY, EASTERN).astimezone(UTC)


def of_day(bets: Iterable[Parlay], day: date, *, debug: bool) -> list[Parlay]:
    """The bets that count for `day`: those belonging to it, a debug example
    game's only with `debug` on."""
    return [
        bet
        for bet in bets
        if bet.legs
        and bet_day(bet) == day
        and (debug or not any(example.is_example(p.leg.game_id) for p in bet.legs))
    ]


def still_open(bets: Iterable[Parlay]) -> int:
    return sum(bet.status == OPEN for bet in bets)


def ready(day: date, now: datetime, bets: Iterable[Parlay]) -> bool:
    """Whether the day's Three Stars are due: the day is over and every one of
    its bets settled, or it is the next day's noon (Eastern) or later."""
    if now < day_bounds(day)[1]:
        return False
    return now >= post_by(day) or not still_open(bets)


def _settled(bet: Parlay) -> datetime:
    return bet.settled_at or bet.placed_at


def three_stars(bets: Iterable[Parlay], is_member: Callable[[int], bool]) -> list[Star]:
    """The day's stars, 1st first: the STARS members (`is_member`) with the
    biggest profit > 0 on the day's settled bets; ties by the bigger best bet's
    payout, then the earlier settled one."""
    by_user: dict[int, list[Parlay]] = {}
    for bet in bets:
        if bet.status != OPEN:
            by_user.setdefault(bet.user_id, []).append(bet)
    stars: list[Star] = []
    for user_id, settled in by_user.items():
        profit = sum((bet.payout or 0) - bet.stake for bet in settled)
        won = [bet for bet in settled if bet.status == WON]
        if profit <= 0 or not won or not is_member(user_id):
            continue
        best = min(won, key=lambda bet: (-(bet.payout or 0), _settled(bet), bet.id))
        stars.append(Star(user_id, profit, best))
    stars.sort(key=lambda s: (-s.profit, -(s.best.payout or 0), _settled(s.best), s.user_id))
    return stars[:STARS]


def day_title(day: date) -> str:
    """ "Three Stars: Sat Dec 27"."""
    return f"Three Stars: {day:%a %b} {day.day}"


def star_line(mark: str, star: Star) -> str:
    """ "⭐⭐⭐ <@1>: +1250 points · best bet: 3-leg parlay, paid 1500"."""
    return (
        f"{mark} <@{star.user_id}>: {star.profit:+d} points · best bet: "
        f"{star.best.kind.lower()}, paid {star.best.payout or 0}"
    )


def open_line(count: int) -> str:
    if count == 1:
        return "1 bet of the day is still open and isn't counted."
    return f"{count} bets of the day are still open and aren't counted."


def stars_text(day: date, stars: list[Star], open_bets: int = 0) -> str:
    """The post: its title, what it is, a line per star (1st first), and how
    many of the day's bets are still open, if any."""
    lines = [f"**{day_title(day)}**", "The day's biggest betting winners, by profit:"]
    lines += [star_line(mark, star) for mark, star in zip(STAR_MARKS, stars, strict=False)]
    if open_bets:
        lines.append(open_line(open_bets))
    return "\n".join(lines)
