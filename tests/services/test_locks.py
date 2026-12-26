import asyncio

from vezina.services.locks import KeyedLocks


async def test_keyed_locks_share_a_key_and_drop_idle_ones():
    locks = KeyedLocks[int]()
    held = locks(1)
    assert locks(1) is held and locks(2) is not held
    async with held:
        assert 1 in locks and locks(1).locked()
    del held
    assert 1 not in locks and len(locks) == 0  # nobody holds or waits on it


async def test_keyed_lock_tables_are_independent():
    """Exile and onboarding take their own tables in order: one user's lock in
    the first never blocks the same user in the second."""
    first, second = KeyedLocks[int](), KeyedLocks[int]()
    async with first(7):
        assert not second(7).locked()
        async with asyncio.timeout(1):
            async with second(7):
                pass
