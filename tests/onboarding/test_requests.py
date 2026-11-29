from dataclasses import replace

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
    assert req.created_at is not None
    assert req == requests.GenderRequest(
        rid, 7, "female", requests.PENDING, reason="typo", created_at=req.created_at
    )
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


async def test_failed_requests_do_not_count_towards_the_cooldown(db):
    assert await requests.last_request_at(db, 7) is None
    rid = await requests.create(db, 7, "female", None)
    assert await requests.last_request_at(db, 7) is not None
    await requests.set_status(db, rid, requests.FAILED)
    assert await requests.last_request_at(db, 7) is None
    denied = await requests.create(db, 7, "female", None)
    await requests.set_status(db, denied, requests.DENIED, handled_by=9)
    assert await requests.last_request_at(db, 7) is not None  # a denial still does


def test_never_posted():
    from datetime import UTC, datetime

    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    old = (now - requests.UNPOSTED_GRACE * 2).isoformat()
    fresh = now.isoformat()
    req = requests.GenderRequest(1, 7, "female", requests.PENDING, created_at=old)
    assert requests.never_posted(req, now)
    assert not requests.never_posted(replace(req, created_at=fresh), now)  # still posting
    assert not requests.never_posted(replace(req, message_id=5), now)
    assert not requests.never_posted(replace(req, created_at=None), now)


async def test_pending_for_message(db):
    rid = await requests.create(db, 7, "female", None)
    await requests.set_message(db, rid, 555)
    assert await requests.pending_for_message(db, 555) == await request_of(db, rid)
    assert await requests.pending_for_message(db, 556) is None
    await requests.set_status(db, rid, requests.DENIED)
    assert await requests.pending_for_message(db, 555) is None  # only pending ones


async def test_overrule_only_a_denied_latest_request(db):
    rid = await requests.create(db, 7, "female", None)
    assert not await requests.overrule(db, rid, 9)  # still pending
    await requests.set_status(db, rid, requests.DENIED)
    assert await requests.overrule(db, rid, 9)
    req = await request_of(db, rid)
    assert req.status == requests.APPROVED and req.handled_by == 9
    assert not await requests.overrule(db, rid, 10)  # already overruled
    assert (await request_of(db, rid)).handled_by == 9
    assert not await requests.overrule(db, 999, 9)


async def test_overrule_superseded_by_a_newer_request(db):
    rid = await requests.create(db, 7, "female", None)
    await requests.set_status(db, rid, requests.DENIED)
    failed = await requests.create(db, 7, "unspecified", None)
    await requests.set_status(db, failed, requests.FAILED)
    other_user = await requests.create(db, 8, "male", None)
    assert other_user  # someone else's request doesn't matter
    assert await requests.overrule(db, rid, 9)  # a failed newer one doesn't count either
    rid2 = await requests.create(db, 7, "male", None)
    await requests.set_status(db, rid2, requests.DENIED)
    await requests.create(db, 7, "unspecified", None)  # asked again since
    assert not await requests.overrule(db, rid2, 9)
    assert (await request_of(db, rid2)).status == requests.DENIED
