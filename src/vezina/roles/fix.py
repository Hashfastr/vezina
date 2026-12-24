"""/fix-roles: pure planning for cleaning up a server's pre-Vezina roles.

Two jobs:

- Legacy team roles: colorless roles named for a team by a short name ("Jets",
  "Leafs", "WPG", "Montreal Canadiens") sitting beside Vezina's own team role
  ("Winnipeg Jets"). Their members move to the Vezina role, then the emptied
  legacy role is deleted. One team per member: a member who already holds a
  Vezina team role just loses the legacy one; a member whose legacy roles name
  several teams, or who is still in onboarding (Unverified), is left alone.
- News roles: every role whose name ends in "news" ("Bruins News") is deleted.

Roles Vezina's layout defines (vezina.layout.spec) are never touched, nor is
any configured moderator role (matched by ID: `[roles] moderator_id` and
`moderator_ids`, whatever it is called), nor are roles the bot can't manage
(managed, @everyone, above the bot's top role), nor roles at or above the top
role of the moderator running it (cogs.fix_roles).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from vezina.cutover.team_roles import fold
from vezina.nhl.teams import BY_ABBREV, TEAMS, Team

# Fan short names beyond each team's abbreviation, common name and full name.
ALIASES: dict[str, str] = {
    "leafs": "TOR",
    "habs": "MTL",
    "sens": "OTT",
    "bolts": "TBL",
    "wings": "DET",
    "canes": "CAR",
    "jackets": "CBJ",
    "isles": "NYI",
    "pens": "PIT",
    "caps": "WSH",
    "hawks": "CHI",
    "avs": "COL",
    "preds": "NSH",
    "utah": "UTA",
    "utah hc": "UTA",
    "utah hockey club": "UTA",
    "knights": "VGK",
    "vegas": "VGK",
    "nucks": "VAN",
}


def _keys() -> dict[str, Team]:
    keys = {fold(alias): BY_ABBREV[abbrev] for alias, abbrev in ALIASES.items()}
    for team in TEAMS:
        for text in (team.abbrev, team.common_name, team.name):
            keys[fold(text)] = team
    return keys


KEYS = _keys()


def legacy_team(name: str) -> Team | None:
    """The team a legacy role named `name` stands for, or None. Vezina's own
    team role (the exact full name) is not legacy."""
    team = KEYS.get(fold(name))
    return None if team is None or name == team.name else team


def is_news_role(name: str) -> bool:
    return fold(name).endswith("news")


@dataclass(frozen=True)
class RoleInfo:
    id: int
    name: str
    color: int = 0
    editable: bool = True  # the bot may assign/delete it for the caller (cogs.fix_roles)


@dataclass(frozen=True)
class MemberInfo:
    id: int
    role_ids: frozenset[int]
    bot: bool = False
    unverified: bool = False


@dataclass(frozen=True)
class MemberMove:
    member_id: int
    add: Team | None  # None: already holds a Vezina team role
    remove: tuple[int, ...]  # legacy role ids


@dataclass
class FixPlan:
    legacy: dict[int, tuple[RoleInfo, Team]] = field(default_factory=dict)  # by role id
    news: list[RoleInfo] = field(default_factory=list)
    moves: list[MemberMove] = field(default_factory=list)
    skipped: dict[int, str] = field(default_factory=dict)  # member id -> why
    delete: list[RoleInfo] = field(default_factory=list)  # emptied legacy roles + news roles
    blocked: list[RoleInfo] = field(default_factory=list)  # would fix, but the bot can't

    @property
    def empty(self) -> bool:
        return not (self.moves or self.delete)


def plan_fix(
    roles: Iterable[RoleInfo],
    members: Iterable[MemberInfo],
    team_roles: Mapping[str, int],
    protected: Iterable[str] = (),
    protected_ids: Iterable[int] = (),
) -> FixPlan:
    """What /fix-roles does. `team_roles`: abbreviation -> id of the guild's
    Vezina team role; `protected`: role names Vezina's layout defines;
    `protected_ids`: roles never touched whatever their name (the moderator roles)."""
    roles = list(roles)
    keep = set(protected) | {t.name for t in TEAMS}
    keep_ids = set(protected_ids)
    p = FixPlan()
    for r in roles:
        if r.name in keep or r.id in keep_ids:
            continue
        team = legacy_team(r.name) if r.color == 0 else None
        if team is None and not is_news_role(r.name):
            continue
        if not r.editable:
            p.blocked.append(r)
        elif team is not None:
            p.legacy[r.id] = (r, team)
        else:
            p.news.append(r)

    vezina_roles = set(team_roles.values())
    stuck: set[int] = set()  # legacy roles a skipped member still holds
    for m in members:
        held = tuple(sorted(rid for rid in m.role_ids if rid in p.legacy))
        if m.bot or not held:
            continue
        if m.unverified:
            p.skipped[m.id] = "in onboarding"
            stuck.update(held)
            continue
        if m.role_ids & vezina_roles:
            p.moves.append(MemberMove(m.id, None, held))
            continue
        teams = {p.legacy[rid][1] for rid in held}
        if len(teams) > 1:
            p.skipped[m.id] = "several teams: " + ", ".join(sorted(t.abbrev for t in teams))
            stuck.update(held)
            continue
        team = teams.pop()
        if team.abbrev not in team_roles:
            p.skipped[m.id] = f"no @{team.name} role (run /setup)"
            stuck.update(held)
            continue
        p.moves.append(MemberMove(m.id, team, held))

    p.delete = [r for rid, (r, _) in p.legacy.items() if rid not in stuck] + p.news
    return p


def describe_fix(p: FixPlan) -> list[str]:
    lines: list[str] = []
    if p.legacy:
        lines.append("Legacy team roles → Vezina team roles:")
        lines += [f"• @{r.name} → @{t.name}" for r, t in p.legacy.values()]
    else:
        lines.append("Legacy team roles: none found.")
    moved = sum(1 for m in p.moves if m.add is not None)
    cleared = len(p.moves) - moved
    lines.append(
        f"Members: {moved} moved to their team role, "
        f"{cleared} already had one (legacy role removed)."
    )
    if p.skipped:
        lines.append(f"Members left alone ({len(p.skipped)}):")
        lines += [f"• <@{uid}>: {why}" for uid, why in p.skipped.items()]
    if p.news:
        lines.append("News roles to delete: " + ", ".join(f"@{r.name}" for r in p.news))
    else:
        lines.append("News roles: none found.")
    kept = [r for r, _ in p.legacy.values() if r not in p.delete]
    if kept:
        lines.append(
            "Legacy roles kept (members left alone still hold them): "
            + ", ".join(f"@{r.name}" for r in kept)
        )
    if p.blocked:
        lines.append(
            "Can't manage (managed, or at or above the bot's top role or yours): "
            + ", ".join(f"@{r.name}" for r in p.blocked)
        )
    return lines
