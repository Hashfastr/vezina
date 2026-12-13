import pytest

from vezina.config import RolesConfig
from vezina.onboarding.flow import (
    Profile,
    RoleChange,
    Step,
    accepts,
    age_roles,
    completion_roles,
    gender_locked,
    gender_roles,
    is_onboarded,
    may_join_women_in_hockey,
    may_set_gender,
    next_step,
)

R = RolesConfig()


@pytest.mark.parametrize(
    ("profile", "step"),
    [
        (None, Step.AGE),
        (Profile(1), Step.AGE),
        (Profile(1, is_minor=False), Step.GENDER),
        (Profile(1, is_minor=True, gender="female"), Step.COMPLETE),
        (Profile(1, gender="male"), Step.AGE),
        (Profile(1, is_minor=False, gender="male", onboarded_at="t"), Step.DONE),
        (Profile(1, is_minor=False, onboarded_at="t"), Step.DONE),
    ],
)
def test_next_step(profile, step):
    assert next_step(profile) is step


def test_accepts_only_current_step():
    p = Profile(1, is_minor=False)
    assert accepts(p, Step.GENDER)
    assert not accepts(p, Step.AGE)
    assert not accepts(Profile(1, is_minor=False, gender="male"), Step.GENDER)


def test_gender_lock_and_force():
    assert not gender_locked(None)
    assert may_set_gender(None, "female")
    locked = Profile(1, gender="male")
    assert gender_locked(locked)
    assert not may_set_gender(locked, "female")
    assert may_set_gender(locked, "female", force=True)
    with pytest.raises(ValueError):
        may_set_gender(None, "other")


def test_age_roles():
    assert age_roles(True, R) == RoleChange(add=(R.minor,))
    assert age_roles(False, R) == RoleChange(remove=(R.minor,))


def test_gender_roles():
    assert gender_roles("female", R) == RoleChange(add=(R.female,), remove=(R.male, R.unspecified))
    male = gender_roles("male", R)
    assert male.add == (R.male,)
    assert set(male.remove) == {R.female, R.unspecified, R.women_in_hockey}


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


def test_women_in_hockey_eligibility():
    assert may_join_women_in_hockey(Profile(1, gender="female"))
    assert not may_join_women_in_hockey(Profile(1, gender="male"))
    assert not may_join_women_in_hockey(Profile(1, gender="unspecified"))
    assert not may_join_women_in_hockey(Profile(1))
    assert not may_join_women_in_hockey(None)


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
