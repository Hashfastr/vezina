"""user_profile reads and writes used by onboarding (and other features).

Every writer upserts, so callers never need to create the row first.
"""

from __future__ import annotations

from vezina import names
from vezina.db import Database, Row, utcnow
from vezina.onboarding.flow import DEFAULT_GENDER, GENDERS, Profile, is_onboarded


async def ensure_profile(db: Database, user_id: int) -> None:
    await db.execute(
        "INSERT INTO user_profile (user_id) VALUES (?) ON CONFLICT (user_id) DO NOTHING",
        (user_id,),
    )


PROFILE_COLUMNS = "user_id, team, is_minor, gender, onboarded_at"


def _profile(row: Row) -> Profile:
    is_minor = None if row["is_minor"] is None else bool(row["is_minor"])
    return Profile(row["user_id"], row["team"], is_minor, row["gender"], row["onboarded_at"])


async def get_profile(db: Database, user_id: int) -> Profile | None:
    row = await db.fetchone(
        f"SELECT {PROFILE_COLUMNS} FROM user_profile WHERE user_id = ?", (user_id,)
    )
    return _profile(row) if row is not None else None


async def onboarding_error(db: Database, user_id: int, doing: str = "trading") -> str | None:
    """Why the member can't play the stocks game (trade, or bet:
    vezina.parlays.placing) yet, or None: it takes a finished onboarding."""
    profile = await get_profile(db, user_id)
    if profile is None or profile.onboarded_at is None:
        return f"Finish onboarding in #{names.WELCOME} before {doing}."
    return None


async def has_onboarded(db: Database, user_id: int) -> bool:
    """Whether `user_id` finished onboarding (flow.is_onboarded)."""
    return is_onboarded(await get_profile(db, user_id))


async def assume_defaults(db: Database, user_id: int) -> Profile:
    """Fill in what onboarding no longer asks: an adult (is_minor 0) whose gender
    is DEFAULT_GENDER. Answers already stored (an earlier member's, a minor role a
    moderator added, a gender role a moderator gave) are kept. Returns the profile."""
    await db.execute(
        "INSERT INTO user_profile (user_id, is_minor, gender) VALUES (?, 0, ?) "
        "ON CONFLICT (user_id) DO UPDATE SET "
        "is_minor = COALESCE(user_profile.is_minor, 0), "
        "gender = COALESCE(user_profile.gender, excluded.gender)",
        (user_id, DEFAULT_GENDER),
    )
    profile = await get_profile(db, user_id)
    assert profile is not None
    return profile


async def mark_minor(db: Database, user_id: int) -> bool:
    """Record that `user_id` holds the minor role (e.g. added by a moderator who
    found out their age), so a rejoin restores it and team moderator checks
    see it. Only clear_minor undoes it. Returns whether the stored answer
    changed."""
    return (
        await db.execute_count(
            "INSERT INTO user_profile (user_id, is_minor) VALUES (?, 1) "
            "ON CONFLICT (user_id) DO UPDATE SET is_minor = 1 "
            "WHERE user_profile.is_minor IS NOT 1",
            (user_id,),
        )
        > 0
    )


async def clear_minor(db: Database, user_id: int) -> bool:
    """Record that a moderator took the minor role off `user_id`: an adult from
    now on (rejoins no longer restore the role). Returns whether it changed."""
    sql = "UPDATE user_profile SET is_minor = 0 WHERE user_id = ? AND is_minor = 1"
    return await db.execute_count(sql, (user_id,)) > 0


async def set_gender(db: Database, user_id: int, gender: str) -> None:
    """Store the gender whose role a moderator gave by hand
    (cogs.onboarding.gender_role_given; onboarding stores DEFAULT_GENDER,
    which only a moderator changes)."""
    if gender not in GENDERS:
        raise ValueError(f"unknown gender: {gender!r}")
    await db.execute(
        "INSERT INTO user_profile (user_id, gender) VALUES (?, ?) "
        "ON CONFLICT (user_id) DO UPDATE SET gender = excluded.gender",
        (user_id, gender),
    )


async def complete_onboarding(db: Database, user_id: int) -> None:
    """Mark onboarding finished; keeps the original timestamp if already set."""
    await ensure_profile(db, user_id)
    await db.execute(
        "UPDATE user_profile SET onboarded_at = COALESCE(onboarded_at, ?) WHERE user_id = ?",
        (utcnow(), user_id),
    )


async def onboarded_profiles(db: Database) -> dict[int, Profile]:
    """Every member who finished onboarding, by user id."""
    rows = await db.fetchall(
        f"SELECT {PROFILE_COLUMNS} FROM user_profile WHERE onboarded_at IS NOT NULL"
    )
    return {r["user_id"]: _profile(r) for r in rows}


async def grandfather(db: Database, user_id: int, team: str | None) -> None:
    """Mark a member from before the bot as onboarded: an adult whose gender is
    "unspecified" (so not a woman), with `team` if they held a team role. Answers
    already stored are kept."""
    await db.execute(
        "INSERT INTO user_profile (user_id, team, is_minor, gender, onboarded_at) "
        "VALUES (?, ?, 0, 'unspecified', ?) ON CONFLICT (user_id) DO UPDATE SET "
        "team = COALESCE(user_profile.team, excluded.team), "
        "is_minor = COALESCE(user_profile.is_minor, 0), "
        "gender = COALESCE(user_profile.gender, 'unspecified'), "
        "onboarded_at = COALESCE(user_profile.onboarded_at, excluded.onboarded_at)",
        (user_id, team, utcnow()),
    )
