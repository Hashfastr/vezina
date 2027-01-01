"""Was the winner an underdog? From the closing moneyline (pure, no I/O).

The odds cache (vezina.odds.cache) keeps each bookmaker's last moneyline for a
game; the odds stop refreshing at puck drop, so after the game they are the
closing line. Each bookmaker's prices are turned into the winner's chance
without the bookmaker's margin (1/odds for each team, scaled to add up to
one), and the bookmakers' chances averaged. At or below `max_chance` the win
is an upset: the end-of-game card says so (games.final_card).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from statistics import median

from vezina.parlays.rules import MILLI, american_text

TITLE = "UNDERDOG WIN"


def winner_chance(winner: str, loser: str, prices: Mapping[str, Mapping[str, int]]) -> float | None:
    """The winner's pre-game chance, margin removed, averaged over the
    bookmakers quoting both teams (`prices`: bookmaker -> team -> odds_milli);
    None when none does."""
    chances = []
    for book in prices.values():
        w, lo = book.get(winner), book.get(loser)
        if not w or not lo or w <= MILLI or lo <= MILLI:
            continue
        implied_w, implied_l = MILLI / w, MILLI / lo
        chances.append(implied_w / (implied_w + implied_l))
    return sum(chances) / len(chances) if chances else None


def underdog_text(
    winner: str | None,
    loser: str,
    prices: Mapping[str, Mapping[str, int]],
    max_chance: float,
) -> str:
    """'UNDERDOG WIN · CAR +165' when the winner's pre-game chance was at most
    `max_chance` (the price shown is the bookmakers' median); '' otherwise,
    or with no winner or no odds."""
    if winner is None:
        return ""
    chance = winner_chance(winner, loser, prices)
    if chance is None or chance > max_chance:
        return ""
    odds = _median_odds(book[winner] for book in prices.values() if book.get(winner))
    return f"{TITLE} · {winner} {american_text(odds)}"


def _median_odds(odds: Iterable[int]) -> int:
    return int(median(odds))
