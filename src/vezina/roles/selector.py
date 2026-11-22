"""Team selector: pure logic for the reaction-role messages in #team-select.

Discord allows at most 20 distinct reactions per message, so the 32 teams are
split into one message per conference (16 each). Policy: one team per user.
The chosen team is stored as its abbreviation in user_profile.team.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from vezina.db import Database, utcnow
from vezina.nhl.teams import BY_ABBREV, CONFERENCES, DIVISIONS, TEAMS, Team

MAX_REACTIONS = 20
INTRO = (
    "React with your team's logo to get its role. "
    "One team per user: picking a new team replaces the old one."
)


@dataclass(frozen=True)
class SelectorMessage:
    """One selector message: a conference, its divisions, and the reaction order."""

    key: str  # 'east' / 'west'
    title: str
    divisions: tuple[tuple[str, tuple[Team, ...]], ...]

    @property
    def kv_key(self) -> str:
        return f"team_select:{self.key}"

    @property
    def teams(self) -> tuple[Team, ...]:
        """Teams in display order, which is also the order reactions are added."""
        return tuple(t for _, teams in self.divisions for t in teams)

    def description(self, emoji_for: Callable[[Team], str]) -> str:
        """Embed text: intro, then each division with one `emoji Team Name` line per team."""
        parts = [INTRO]
        for division, teams in self.divisions:
            lines = "\n".join(f"{emoji_for(t)} {t.name}" for t in teams)
            parts.append(f"**{division}**\n{lines}")
        return "\n\n".join(parts)


def _conference_message(conference: str, teams: Iterable[Team]) -> SelectorMessage:
    members = [t for t in teams if t.conference == conference]
    divisions = tuple(
        (d, group) for d in DIVISIONS if (group := tuple(t for t in members if t.division == d))
    )
    return SelectorMessage(conference[:4].lower(), f"{conference} Conference", divisions)


def selector_messages(teams: Iterable[Team] = TEAMS) -> list[SelectorMessage]:
    """The two selector messages (Eastern 'east', Western 'west'), grouped by division."""
    teams = tuple(teams)
    return [_conference_message(c, teams) for c in CONFERENCES]


def message_for_team(team: Team) -> SelectorMessage:
    """The selector message that carries `team`'s reaction."""
    return next(m for m in selector_messages() if team in m.teams)


@dataclass(frozen=True)
class SelectionChange:
    """What to do after a reaction: roles to add/remove and the new profile team."""

    add: Team | None
    remove: Team | None
    team: str | None  # abbreviation to store in user_profile.team


def resolve_selection(current_team: str | None, reacted: Team, added: bool) -> SelectionChange:
    """Decide the role change for a reaction on `reacted` by a user whose team is `current_team`.

    - adding a reaction picks that team, replacing any other current team;
    - removing the reaction on the current team clears it;
    - removing any other reaction (e.g. the bot cleaning up after a switch) does nothing.
    """
    if added:
        old = (
            BY_ABBREV.get(current_team)
            if current_team is not None and current_team != reacted.abbrev
            else None
        )
        return SelectionChange(add=reacted, remove=old, team=reacted.abbrev)
    if current_team == reacted.abbrev:
        return SelectionChange(add=None, remove=reacted, team=None)
    return SelectionChange(add=None, remove=None, team=current_team)


def format_ref(channel_id: int, message_id: int) -> str:
    return f"{channel_id}:{message_id}"


def parse_ref(value: str | None) -> tuple[int, int] | None:
    """Parse a kv 'channel_id:message_id' value; None if absent or malformed."""
    try:
        channel_id, message_id = (int(x) for x in (value or "").split(":"))
    except ValueError:
        return None
    return channel_id, message_id


async def selector_refs(db: Database) -> dict[int, SelectorMessage]:
    """Stored selector messages keyed by Discord message id."""
    refs = {}
    for msg in selector_messages():
        ref = parse_ref(await db.kv_get(msg.kv_key))
        if ref is not None:
            refs[ref[1]] = msg
    return refs


async def get_user_team(db: Database, user_id: int) -> str | None:
    """The user's chosen team abbreviation, or None."""
    row = await db.fetchone("SELECT team FROM user_profile WHERE user_id = ?", (user_id,))
    return row["team"] if row else None


async def set_user_team(db: Database, user_id: int, team: str | None) -> None:
    """Upsert the user's team (None clears it); team_since restarts on a change."""
    await db.execute(
        "INSERT INTO user_profile (user_id, team, team_since) VALUES (?, ?, ?) "
        "ON CONFLICT (user_id) DO UPDATE SET team = excluded.team, team_since = CASE "
        "WHEN user_profile.team IS excluded.team THEN user_profile.team_since "
        "ELSE excluded.team_since END",
        (user_id, team, utcnow()),
    )
