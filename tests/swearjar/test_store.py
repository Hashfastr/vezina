from collections import Counter
from datetime import UTC, datetime, timedelta

from tests.swearjar.seed import AT, seed
from vezina import privacy
from vezina.onboarding import store as profiles
from vezina.swearjar import store
from vezina.swearjar.rules import MessageSwears


async def test_count_message_returns_the_new_total(db):
    assert await store.total(db, 1) == 0
    assert await seed(db, 1, Counter({"shit": 2, "fuck": 1}), AT) == 3
    assert await seed(db, 1, Counter({"shit": 1}), AT + timedelta(minutes=1)) == 4
    assert await seed(db, 2, {"damn": 1}, AT) == 1
    assert await store.total(db, 1) == 4
    rows = await db.fetchall("SELECT term, count, last_at FROM swear_counts WHERE user_id = 1")
    by_term = {r["term"]: (r["count"], r["last_at"]) for r in rows}
    assert by_term == {
        "shit": (3, (AT + timedelta(minutes=1)).isoformat()),
        "fuck": (1, AT.isoformat()),
    }


async def test_count_message_ignores_zero_counts(db):
    assert await seed(db, 1, {"shit": 0}, AT) == 0
    assert await db.fetchall("SELECT * FROM swear_counts") == []
    assert await db.fetchall("SELECT * FROM swear_messages") == []


def swears(message_id, user_id, counts, at=AT, channel_id=8) -> MessageSwears:
    return MessageSwears(message_id, channel_id, user_id, at, counts)


async def test_a_message_is_counted_once(db):
    """Live counting and the /cutover swears backfill may both see a message."""
    assert await store.count_message(db, swears(10, 1, {"shit": 2})) == (2, 2)
    assert await store.count_message(db, swears(10, 1, {"shit": 2})) == (0, 2)
    assert await store.record(db, [swears(10, 1, {"shit": 2}), swears(11, 1, {"damn": 1})]) == {
        11: 1
    }
    assert await store.record(db, [swears(10, 1, {"shit": 2}), swears(11, 1, {"damn": 1})]) == {}
    assert await store.total(db, 1) == 3


async def test_a_term_new_to_a_counted_message_is_added(db):
    """(message, term) is the unit: a term the list gained since still counts."""
    await store.record(db, [swears(10, 1, {"shit": 1})])
    assert await store.record(db, [swears(10, 1, {"shit": 1, "crap": 2})]) == {10: 2}
    assert await store.total(db, 1) == 3


async def test_an_older_message_keeps_the_last_counted_time(db):
    later = AT + timedelta(days=1)
    await store.record(db, [swears(10, 1, {"shit": 1}, at=later)])
    await store.record(db, [swears(5, 1, {"shit": 1}, at=AT)])  # backfilled
    row = await db.fetchone("SELECT count, last_at FROM swear_counts WHERE user_id = 1")
    assert row is not None and (row["count"], row["last_at"]) == (2, later.isoformat())


async def test_retract_takes_a_deleted_messages_counts_back(db):
    await store.record(db, [swears(10, 1, {"shit": 2, "damn": 1}), swears(11, 1, {"shit": 1})])
    assert await store.retract(db, [10]) == 3
    assert await store.total(db, 1) == 1
    rows = await db.fetchall("SELECT term, count FROM swear_counts")
    assert [(r["term"], r["count"]) for r in rows] == [("shit", 1)]  # damn's row reached 0
    rows = await db.fetchall("SELECT message_id FROM swear_messages")
    assert [r["message_id"] for r in rows] == [11]


async def test_retract_many_messages_of_several_members(db):
    await store.record(
        db,
        [
            swears(10, 1, {"shit": 2}),
            swears(11, 1, {"shit": 1}),
            swears(12, 2, {"fuck": 1}),
            swears(13, 2, {"fuck": 4}),
        ],
    )
    assert await store.retract(db, {10, 11, 12, 99}) == 4
    assert await store.total(db, 1) == 0
    assert await store.total(db, 2) == 4
    assert await db.fetchone("SELECT * FROM swear_counts WHERE user_id = 1") is None


async def test_retract_of_an_uncounted_or_retracted_message_changes_nothing(db):
    await store.record(db, [swears(10, 1, {"shit": 2})])
    assert await store.retract(db, [99]) == 0
    assert await store.retract(db, []) == 0
    assert await store.retract(db, [10]) == 2
    assert await store.retract(db, [10]) == 0  # a second delete event
    assert await store.total(db, 1) == 0
    # deleted for good: counting the message again counts it afresh
    assert await store.record(db, [swears(10, 1, {"shit": 2})]) == {10: 2}


async def test_retract_channel_takes_a_deleted_threads_counts_back(db):
    await store.record(
        db,
        [
            swears(10, 1, {"shit": 2}, channel_id=80),
            swears(11, 2, {"fuck": 1}, channel_id=80),
            swears(12, 1, {"shit": 1}),  # another channel's: kept
        ],
    )
    assert await store.retract_channel(db, 80) == 3
    assert await store.total(db, 1) == 1
    assert await store.total(db, 2) == 0
    assert await store.retract_channel(db, 80) == 0
    rows = await db.fetchall("SELECT message_id FROM swear_messages")
    assert [r["message_id"] for r in rows] == [12]


async def test_leaders_overall_and_by_terms(db):
    await seed(db, 1, {"shit": 5}, AT)
    await seed(db, 2, {"fuck": 3, "fucking": 3}, AT)
    await seed(db, 3, {"fuck": 1, "shit": 1}, AT)
    assert await store.leaders(db) == [(2, 6), (1, 5), (3, 2)]
    assert await store.leaders(db, limit=2) == [(2, 6), (1, 5)]
    assert await store.leaders(db, terms={"fuck", "fucking"}) == [(2, 6), (3, 1)]
    assert await store.leaders(db, terms={"shit"}) == [(1, 5), (3, 1)]
    assert await store.leaders(db, terms={"damn"}) == []
    assert await store.leaders(db, terms=set()) == []


async def test_leaders_ties_are_ordered_by_member(db):
    for user in (9, 4, 6):
        await seed(db, user, {"damn": 2}, AT)
    assert await store.leaders(db) == [(4, 2), (6, 2), (9, 2)]


async def test_leaders_leave_out_departed_members(db):
    await profiles.assume_defaults(db, 1)
    await profiles.assume_defaults(db, 2)
    await seed(db, 1, {"shit": 9}, AT)
    await seed(db, 2, {"shit": 1}, AT)
    await seed(db, 3, {"shit": 2}, AT)  # no profile: still listed
    await privacy.mark_left(db, 1)
    assert await store.leaders(db) == [(3, 2), (2, 1)]
    assert await store.leaders(db, terms={"shit"}) == [(3, 2), (2, 1)]
    await privacy.mark_returned(db, 1)
    assert (await store.leaders(db))[0] == (1, 9)


async def test_terms_with_counts_most_counted_first(db):
    assert await store.terms_with_counts(db) == []
    await seed(db, 1, {"shit": 1, "damn": 1}, AT)
    await seed(db, 2, {"shit": 2, "crap": 1}, AT)
    assert await store.terms_with_counts(db) == ["shit", "crap", "damn"]


async def test_purge_departed_removes_their_counts(db):
    await profiles.assume_defaults(db, 1)
    await profiles.assume_defaults(db, 2)
    await seed(db, 1, {"shit": 3}, AT)
    await seed(db, 2, {"shit": 1}, AT)
    old = (datetime.now(UTC) - timedelta(days=100)).isoformat()
    await db.execute("UPDATE user_profile SET left_at = ? WHERE user_id = 1", (old,))
    assert await privacy.purge_departed(db, datetime.now(UTC) - timedelta(days=90)) == 1
    assert await store.total(db, 1) == 0
    assert await store.total(db, 2) == 1
    rows = await db.fetchall("SELECT DISTINCT user_id FROM swear_messages")
    assert [r["user_id"] for r in rows] == [2]
