"""A bookmaker's player names as NHL players (pure; vezina-bra).

Player props name players as the bookmaker writes them ("Tim Stutzle",
"Mitch Marner", "J.T. Miller", "C. McDavid"). A prop is offered only on a
player matched to exactly one NHL player of its game's two rosters
(vezina.contracts.players.parse_roster, the NHL's /roster/<team>/current):

- accents, case, dots, apostrophes and hyphens don't count ("Stützle" is
  "Stutzle", "Brandsegg-Nygård" is "Brandsegg Nygard", "JT" is "J.T.");
- a first name may be written short or long ("Mitch" / "Mitchell", "Alex" /
  "Alexander": vezina.contracts.players.FIRST_NAME_GROUPS), a Russian surname
  either way ("Silaev" / "Silayev");
- an initial stands for the first name ("C. McDavid").

Two players fitting the name (VAN's two Elias Petterssons) or none: no match,
so no offer; never a guess, since the leg is settled on that player's stats.
"""

from __future__ import annotations

from collections.abc import Sequence

from vezina.contracts.players import Player, first_names, last_names, normalize

GOALIE = "G"  # Player.position


def _full_names(player: Player) -> set[str]:
    """Every way of writing the player's name, normalized."""
    return {
        f"{normalize(first)} {normalize(last)}"
        for first in first_names(player.first)
        for last in last_names(player.last)
    }


def _initialled(name: str, player: Player) -> bool:
    """Whether `name` (normalized) is the player's first initial and last name."""
    initial, _, last = name.partition(" ")
    first = normalize(player.first)
    return (
        len(initial) == 1
        and first.startswith(initial)
        and last in {normalize(v) for v in last_names(player.last)}
    )


def match_player(name: str, players: Sequence[Player]) -> Player | None:
    """The one player of `players` named `name` (see the module), else None."""
    wanted = normalize(name)
    if not wanted:
        return None
    found = [p for p in players if wanted in _full_names(p)]
    if not found:
        found = [p for p in players if _initialled(wanted, p)]
    unique = {p.nhl_id: p for p in found}
    return next(iter(unique.values())) if len(unique) == 1 else None


def is_goalie(player: Player) -> bool:
    return player.position == GOALIE
