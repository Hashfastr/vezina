"""Pure decision logic for team-moderator nominations and polls."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from vezina.nhl.teams import Team

YES = "✅"
NO = "❌"


@dataclass(frozen=True)
class Outcome:
    """Result of a closed poll."""

    passed: bool
    yes: int
    no: int


def poll_closes_at(opened: datetime, tz: str) -> datetime:
    """Midnight (in `tz`) ending the day after `opened`, in UTC: a poll opened any
    time on Monday closes when Tuesday ends, so it runs 24-48 hours."""
    zone = ZoneInfo(tz)
    day = opened.astimezone(zone).date() + timedelta(days=2)
    return datetime.combine(day, time(), tzinfo=zone).astimezone(UTC)


def tally(yes_ids: Iterable[int], no_ids: Iterable[int], min_turnout: int) -> Outcome:
    """Count a poll. Passes when yes > no and yes + no >= min_turnout.

    A user who reacted both ways cancels out and counts for neither side.
    """
    yes, no = set(yes_ids), set(no_ids)
    both = yes & no
    yes, no = yes - both, no - both
    passed = len(yes) > len(no) and len(yes) + len(no) >= min_turnout
    return Outcome(passed=passed, yes=len(yes), no=len(no))


def failure_reason(outcome: Outcome, min_turnout: int, cast: int, nominee_ok: bool) -> str:
    """Why a poll failed, for the announcement. `cast` counts every vote received,
    eligible or not, so voters can see when theirs weren't counted."""
    if not nominee_ok:
        return "the nominee is no longer a fan of the team."
    counted = outcome.yes + outcome.no
    parts = []
    if counted < min_turnout:
        parts.append(f"{counted} eligible vote(s), at least {min_turnout} needed")
    if outcome.yes <= outcome.no:
        parts.append("approvals must outnumber rejections")
    reason = "; ".join(parts) or "not approved"
    if cast > counted:
        reason += (
            f" ({cast - counted} vote(s) not counted: the nominee's own, or from members "
            "not yet eligible to vote)"
        )
    return reason + "."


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


@dataclass(frozen=True)
class Standing:
    """What election eligibility depends on, for one member."""

    onboarded: bool
    is_minor: bool
    account_days: float  # Discord account age
    member_days: float  # time in the server
    team: str | None  # stored team pick
    team_since: datetime | None  # when it was picked (None: before this was tracked)


def standing_error(s: Standing, cfg, who: str) -> str | None:
    """Why `who` ("You" / "They") can't take part in an election, or None.
    Guards against fresh alt accounts deciding team-moderator polls."""
    if not s.onboarded:
        return f"{who} must finish onboarding first."
    if s.account_days < cfg.min_account_days:
        return f"{who} need a Discord account at least {cfg.min_account_days} days old."
    if s.member_days < cfg.min_member_days:
        return f"{who} must have been in the server at least {cfg.min_member_days} days."
    return None


def nominee_error(s: Standing, cfg) -> str | None:
    if error := standing_error(s, cfg, "They"):
        return error
    if s.is_minor and not cfg.minors_can_moderate:
        return "They can't be a team moderator."  # never names the minor role
    return None


def vote_counts(s: Standing, team: str, cfg, nominated_at: datetime | None) -> bool:
    """A vote counts from an established member who already backed `team` when the
    poll opened (switching teams to vote in another team's poll doesn't count)."""
    if standing_error(s, cfg, "") is not None or s.team != team:
        return False
    return s.team_since is None or nominated_at is None or s.team_since <= nominated_at
