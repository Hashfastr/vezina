import pytest

from vezina.config import RolesConfig
from vezina.onboarding.flow import (
    DEFAULT_GENDER,
    Profile,
    RoleChange,
    completion_roles,
    gated_roles,
    gender_locked,
    gender_roles,
    is_onboarded,
    may_set_gender,
)

R = RolesConfig()


def test_gender_lock_and_force():
    assert not gender_locked(None)
    assert may_set_gender(None, "female")
    locked = Profile(1, gender="male")
    assert gender_locked(locked)
    assert not may_set_gender(locked, "female")
    assert may_set_gender(locked, "female", force=True)
    with pytest.raises(ValueError):
        may_set_gender(None, "other")


def test_the_assumed_unspecified_gender_changes_only_with_force():
    assumed = Profile(1, is_minor=False, gender=DEFAULT_GENDER, onboarded_at="t")
    assert DEFAULT_GENDER == "unspecified"
    assert not may_set_gender(assumed, "female")
    assert may_set_gender(assumed, "female", force=True)


def test_gender_roles():
    assert gender_roles("female", R) == RoleChange(add=(R.female,), remove=(R.male, R.unspecified))
    male = gender_roles("male", R)
    assert male.add == (R.male,)
    assert set(male.remove) == {R.female, R.unspecified}


def test_completion_roles():
    change = completion_roles(Profile(1, is_minor=True, gender="unspecified"), R)
    assert set(change.add) == {R.minor, R.unspecified}
    assert R.unverified in change.remove and R.minor not in change.remove
    adult = completion_roles(Profile(1, is_minor=False), R)
    assert adult.add == () and set(adult.remove) == {R.unverified}


def test_completion_never_removes_the_minor_role():
    # a moderator may add it by hand (the member lied about their age); restoring
    # an adult's profile must not take it away again (vezina-efb.142)
    for profile in (
        Profile(1, is_minor=False),
        Profile(1, is_minor=False, gender="male", onboarded_at="t"),
    ):
        assert R.minor not in completion_roles(profile, R).remove


def test_completion_never_removes_women_in_hockey():
    """Moderators give Women in Hockey by hand, whatever the stored gender:
    restores (startup, rejoin, "Get started") must not take it away."""
    for gender in (None, "male", "female", "unspecified"):
        profile = Profile(1, is_minor=False, gender=gender, onboarded_at="t")
        change = completion_roles(profile, R)
        assert R.women_in_hockey not in change.remove
        assert R.women_in_hockey not in change.add


def test_completion_restores_the_team_role_after_a_rejoin():
    from vezina.config import RolesConfig
    from vezina.onboarding.flow import Profile, completion_roles

    change = completion_roles(Profile(1, "TOR", False, "male", "2026-01-01"), RolesConfig())
    assert "Toronto Maple Leafs" in change.add


@pytest.mark.parametrize(
    ("profile", "onboarded"),
    [
        (None, False),
        (Profile(1, is_minor=True, gender="female"), False),
        (Profile(1, is_minor=True, gender="female", onboarded_at="t"), True),
    ],
)
def test_is_onboarded(profile, onboarded):
    assert is_onboarded(profile) is onboarded


def test_gated_roles_take_every_access_role():
    """Each grants channel access that would override Unverified's deny."""
    removed = set(gated_roles(R).remove)
    assert {R.women_in_hockey, R.news, R.swear_jar, "Toronto Maple Leafs"} <= removed
