"""Onboarding state machine and role decisions. Pure: no Discord, no DB.

The flow is derived entirely from the stored profile, so any button click can
recompute "where is this user?" without remembering in-memory state:

    AGE -> GENDER (skipped when a gender is already locked in) -> COMPLETE -> DONE
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from vezina.config import RolesConfig
from vezina.nhl import teams

GENDERS = ("male", "female", "unspecified")


class Step(StrEnum):
    AGE = "age"
    GENDER = "gender"
    COMPLETE = "complete"  # all answers in; onboarding not yet finalised
    DONE = "done"  # onboarding finished earlier


@dataclass(frozen=True)
class Profile:
    user_id: int
    team: str | None = None
    is_minor: bool | None = None
    gender: str | None = None
    onboarded_at: str | None = None


@dataclass(frozen=True)
class RoleChange:
    """Role names to add to and remove from a member."""

    add: tuple[str, ...] = ()
    remove: tuple[str, ...] = ()

    def __add__(self, other: RoleChange) -> RoleChange:
        return RoleChange(self.add + other.add, self.remove + other.remove)


def next_step(profile: Profile | None) -> Step:
    if profile is None or profile.is_minor is None:
        return Step.AGE
    if profile.onboarded_at is not None:
        return Step.DONE
    if profile.gender is None:
        return Step.GENDER
    return Step.COMPLETE


def is_onboarded(profile: Profile | None) -> bool:
    """Whether the member finished onboarding: their completion roles are restored
    (on rejoin too) instead of sending them through the flow again."""
    return profile is not None and profile.onboarded_at is not None


def accepts(profile: Profile | None, step: Step) -> bool:
    """Whether an answer for `step` is valid now. Stale or repeated clicks are not,
    so age and gender cannot be changed by re-clicking old buttons."""
    return next_step(profile) is step


def gender_locked(profile: Profile | None) -> bool:
    return profile is not None and profile.gender is not None


def may_set_gender(profile: Profile | None, gender: str, *, force: bool = False) -> bool:
    """Gender may be set once; afterwards only with force (moderator approval)."""
    if gender not in GENDERS:
        raise ValueError(f"unknown gender: {gender!r}")
    return force or not gender_locked(profile)


def gender_role(gender: str, roles: RolesConfig) -> str:
    return {"male": roles.male, "female": roles.female, "unspecified": roles.unspecified}[gender]


def age_roles(is_minor: bool, roles: RolesConfig) -> RoleChange:
    """Roles for an explicit age answer: the only place the minor role is removed."""
    return RoleChange(add=(roles.minor,)) if is_minor else RoleChange(remove=(roles.minor,))


def gender_roles(gender: str, roles: RolesConfig) -> RoleChange:
    """Exactly one gender role; also drops Women in Hockey when not female."""
    others = tuple(gender_role(g, roles) for g in GENDERS if g != gender)
    if gender != "female":
        others += (roles.women_in_hockey,)
    return RoleChange(add=(gender_role(gender, roles),), remove=others)


def completion_roles(profile: Profile, roles: RolesConfig) -> RoleChange:
    """Roles for a finished profile: drop Unverified and (re)apply the answers.
    Idempotent, so it also restores roles for members who left and rejoined.
    The minor role is one-way here: added for a minor, never removed for an
    adult, as a moderator may have added it by hand (the member lied about their
    age) and restores run on every startup/reconnect and "Get started" click."""
    change = RoleChange(remove=(roles.unverified,))
    if profile.is_minor:
        change += RoleChange(add=(roles.minor,))
    if profile.gender is not None:
        change += gender_roles(profile.gender, roles)
    if (team := teams.BY_ABBREV.get(profile.team or "")) is not None:
        change += RoleChange(add=(team.name,))  # their team pick survives a rejoin too
    return change


def may_join_women_in_hockey(profile: Profile | None) -> bool:
    return profile is not None and profile.gender == "female"


def gated_roles(roles: RolesConfig) -> RoleChange:
    """Roles a member still in onboarding must not hold: each grants channel
    access that would override Unverified's deny (and skip the age gate)."""
    return RoleChange(remove=(*(t.name for t in teams.TEAMS), roles.women_in_hockey, roles.news))
