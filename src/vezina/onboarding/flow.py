"""Onboarding role decisions. Pure: no Discord, no DB.

Members aren't asked their age or gender: finishing onboarding ("Get started")
assumes an adult whose gender is "unspecified" (store.assume_defaults), keeping
any answer already stored. Moderators opt members in later: the minor role by
hand (completion_roles never takes it away), the gender by giving its role by
hand (cogs.onboarding stores it: store.set_gender). Women in Hockey
is given by hand too: nothing here takes it away from a finished member.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from vezina.config import RolesConfig
from vezina.nhl import teams

GENDERS = ("male", "female", "unspecified")
DEFAULT_GENDER = "unspecified"  # assumed for new members, see store.assume_defaults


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


def is_onboarded(profile: Profile | None) -> bool:
    """Whether the member finished onboarding: their completion roles are restored
    (on rejoin too) instead of sending them through the flow again."""
    return profile is not None and profile.onboarded_at is not None


def gender_role(gender: str, roles: RolesConfig) -> str:
    return {"male": roles.male, "female": roles.female, "unspecified": roles.unspecified}[gender]


def gender_role_names(roles: RolesConfig) -> frozenset[str]:
    """Every gender role's name."""
    return frozenset(gender_role(g, roles) for g in GENDERS)


def hand_given_gender(roles: RolesConfig, held: Iterable[str], stored: str | None) -> str | None:
    """The gender whose role a member holds (`held`: role names) besides their
    stored one's: a moderator gave it by hand, as the bot only gives the
    stored gender's role. None if there is none, or several (no telling which
    is meant)."""
    by_role = {gender_role(g, roles): g for g in GENDERS}
    given = {by_role[name] for name in held if name in by_role} - {stored}
    return given.pop() if len(given) == 1 else None


def gender_roles(gender: str, roles: RolesConfig) -> RoleChange:
    """Exactly one gender role. Women in Hockey is left alone: moderators give
    it by hand, whatever the stored gender."""
    others = tuple(gender_role(g, roles) for g in GENDERS if g != gender)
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


def gated_roles(roles: RolesConfig) -> RoleChange:
    """Roles a member still in onboarding must not hold: each grants channel
    access that would override Unverified's deny."""
    return RoleChange(
        remove=(
            *(t.name for t in teams.TEAMS),
            roles.women_in_hockey,
            roles.news,
            roles.swear_jar,
        )
    )
