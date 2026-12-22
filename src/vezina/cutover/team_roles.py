"""Which of an existing server's roles become Vezina team roles. Pure: no Discord.

/setup finds team roles by their full name ("Toronto Maple Leafs"). A server's
own team roles under another name ("Maple Leafs", "TOR", "Leafs") would
otherwise sit beside a fresh duplicate, so /setup renames them first, keeping
their members (and so the members' teams):

- mapped: `/cutover map-role old:@Leafs team:TOR` names the role explicitly;
- matched: a role named exactly the team's abbreviation or common name (any
  case, accents ignored: "maple leafs", "Canadiens", "MTL") when it is the
  only role that does.

A team whose full-name role already exists is left alone: that role is used.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from vezina.nhl.teams import BY_ABBREV, TEAMS, Team


@dataclass(frozen=True)
class RoleRename:
    role_id: int
    name: str  # current name
    team: Team

    @property
    def new_name(self) -> str:
        return self.team.name


def fold(text: str) -> str:
    """Case- and accent-insensitive form: 'Montréal ' -> 'montreal'."""
    decomposed = unicodedata.normalize("NFKD", text.strip())
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def team_role_renames(
    roles: Iterable[tuple[int, str]], mapping: Mapping[int, str]
) -> list[RoleRename]:
    """Renames for `roles` ((id, name) pairs) given /cutover map-role choices
    (`mapping`: role id -> team abbreviation). At most one role per team; a
    mapped role wins over a name match."""
    roles = list(roles)
    existing = {name for _, name in roles}
    open_teams = [t for t in TEAMS if t.name not in existing]
    chosen: dict[str, RoleRename] = {}
    taken: set[int] = set()
    for role_id, name in roles:
        team = BY_ABBREV.get(mapping.get(role_id, ""))
        if team is not None and team in open_teams and team.abbrev not in chosen:
            chosen[team.abbrev] = RoleRename(role_id, name, team)
            taken.add(role_id)
    for team in open_teams:
        if team.abbrev in chosen:
            continue
        keys = {fold(team.abbrev), fold(team.common_name)}
        hits = [(i, n) for i, n in roles if i not in taken and fold(n) in keys]
        if len(hits) == 1:
            chosen[team.abbrev] = RoleRename(*hits[0], team)
            taken.add(hits[0][0])
    return sorted(chosen.values(), key=lambda r: r.team.name)


def describe_renames(renames: Iterable[RoleRename]) -> list[str]:
    renames = list(renames)
    if not renames:
        return ["Team roles to reuse: none (`/cutover map-role` to choose)"]
    return [
        "Team roles to reuse (renamed, members kept):",
        *(f"• @{r.name} → @{r.new_name}" for r in renames),
    ]
