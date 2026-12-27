import pytest

from vezina.onboarding import store
from vezina.onboarding.flow import Profile


async def profile_of(db, user_id) -> Profile:
    profile = await store.get_profile(db, user_id)
    assert profile is not None
    return profile


async def test_get_profile_missing_and_ensure(db):
    assert await store.get_profile(db, 1) is None
    await store.ensure_profile(db, 1)
    await store.ensure_profile(db, 1)
    assert await store.get_profile(db, 1) == Profile(1)


async def test_set_gender_stores_the_latest(db):
    await store.set_gender(db, 1, "male")
    assert (await profile_of(db, 1)).gender == "male"
    await store.set_gender(db, 1, "female")
    assert (await profile_of(db, 1)).gender == "female"
    with pytest.raises(ValueError):
        await store.set_gender(db, 1, "other")


async def test_has_onboarded(db):
    assert not await store.has_onboarded(db, 1)  # no profile
    await store.assume_defaults(db, 1)
    assert not await store.has_onboarded(db, 1)
    await store.complete_onboarding(db, 1)
    assert await store.has_onboarded(db, 1)


async def test_complete_onboarding_keeps_first_timestamp(db):
    await store.complete_onboarding(db, 1)
    first = (await profile_of(db, 1)).onboarded_at
    assert first
    await store.complete_onboarding(db, 1)
    assert (await profile_of(db, 1)).onboarded_at == first


async def test_assume_defaults_makes_an_adult_of_unspecified_gender(db):
    profile = await store.assume_defaults(db, 1)
    assert profile == Profile(1, is_minor=False, gender="unspecified")
    assert await store.get_profile(db, 1) == profile


async def test_assume_defaults_keeps_stored_answers(db):
    await store.mark_minor(db, 1)  # a minor role a moderator added
    await store.set_gender(db, 2, "female")  # a gender role a moderator gave
    assert (await store.assume_defaults(db, 1)).is_minor is True
    assert (await store.assume_defaults(db, 2)).gender == "female"


async def test_a_hand_given_gender_replaces_the_assumed_one(db):
    await store.assume_defaults(db, 1)
    await store.set_gender(db, 1, "female")
    assert (await profile_of(db, 1)).gender == "female"
