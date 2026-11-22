"""Pure decision logic for team-moderator nominations and polls."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from vezina.nhl.teams import Team

YES = "✅"
NO = "❌"


@dataclass(frozen=True)
class Outcome:
    """Result of a closed poll."""

    passed: bool
    yes: int
    no: int


def tally(yes_ids: Iterable[int], no_ids: Iterable[int], min_turnout: int) -> Outcome:
    """Count a poll. Passes when yes > no and yes + no >= min_turnout.

    A user who reacted both ways cancels out and counts for neither side.
    """
    yes, no = set(yes_ids), set(no_ids)
    both = yes & no
    yes, no = yes - both, no - both
    passed = len(yes) > len(no) and len(yes) + len(no) >= min_turnout
    return Outcome(passed=passed, yes=len(yes), no=len(no))


def nomination_error(
    team: Team | None,
    *,
    nominator_id: int,
    nominee_id: int,
    nominee_is_bot: bool,
    nominee_on_team: bool,
    nominee_is_mod: bool,
    nominee_has_open: bool,
) -> str | None:
    """Why a nomination is not allowed, or None if it is."""
    if team is None:
        return "You need a team role to nominate a team moderator."
    if nominee_is_bot:
        return "Bots cannot be nominated."
    if nominee_id == nominator_id:
        return "You cannot nominate yourself."
    if not nominee_on_team:
        return f"The nominee must also be a {team.name} fan."
    if nominee_is_mod:
        return f"They are already a {team.name} moderator."
    if nominee_has_open:
        return "They already have an open nomination."
    return None
