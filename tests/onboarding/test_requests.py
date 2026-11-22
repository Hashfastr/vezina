import pytest

from vezina.onboarding import requests
from vezina.onboarding.flow import Profile

MALE = Profile(1, is_minor=False, gender="male", onboarded_at="t")


async def request_of(db, request_id) -> requests.GenderRequest:
    req = await requests.get(db, request_id)
    assert req is not None
    return req


@pytest.mark.parametrize(
    ("profile", "requested", "pending", "error"),
    [
        (MALE, "female", False, None),
        (MALE, "unspecified", False, None),
        (None, "female", False, "finish onboarding"),
        (Profile(1, is_minor=False), "female", False, "finish onboarding"),
        (MALE, "male", False, "already your profile gender"),
        (MALE, "female", True, "pending request"),
        (MALE, "robot", False, "Unknown gender"),
    ],
)
def test_validate_request(profile, requested, pending, error):
    result = requests.validate_request(profile, requested, pending)
    assert result is None if error is None else error in result


async def test_create_get_and_pending_for(db):
    assert await requests.get(db, 1) is None
    assert await requests.pending_for(db, 7) is None
    rid = await requests.create(db, 7, "female", "typo")
    req = await request_of(db, rid)
    assert req == requests.GenderRequest(rid, 7, "female", requests.PENDING, reason="typo")
    assert await requests.pending_for(db, 7) == req
    await requests.set_message(db, rid, 555)
    assert (await request_of(db, rid)).message_id == 555


async def test_set_status_only_once(db):
    rid = await requests.create(db, 7, "female", None)
    assert await requests.set_status(db, rid, requests.APPROVED, handled_by=9)
    assert not await requests.set_status(db, rid, requests.DENIED, handled_by=10)
    req = await request_of(db, rid)
    assert req.status == requests.APPROVED and req.handled_by == 9
    assert await requests.pending_for(db, 7) is None
    assert not await requests.set_status(db, 999, requests.DENIED)


async def test_set_status_joins_an_open_transaction(db):
    rid = await requests.create(db, 7, "female", None)
    with pytest.raises(RuntimeError):
        async with db.transaction():
            assert await requests.set_status(db, rid, requests.APPROVED, handled_by=9)
            raise RuntimeError
    assert (await request_of(db, rid)).status == requests.PENDING  # rolled back
