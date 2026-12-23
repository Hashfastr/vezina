import pytest

from vezina.boarding import store


async def got(db, message_id) -> store.Post:
    post = await store.get(db, message_id)
    assert post is not None
    return post


async def test_a_member_counts_once_however_many_emojis(db):
    await store.add_reaction(db, 100, 5, 1, "😂")
    await store.add_reaction(db, 100, 5, 1, "🔥")
    await store.add_reaction(db, 100, 5, 1, "😂")  # duplicate event
    post = await store.add_reaction(db, 100, 5, 2, "😂")
    assert post.reactors == 2 and not post.boarded


async def test_removing_one_of_several_emojis_keeps_the_member(db):
    await store.add_reaction(db, 100, 5, 1, "😂")
    await store.add_reaction(db, 100, 5, 1, "🔥")
    await store.remove_reaction(db, 100, 1, "😂")
    assert (await got(db, 100)).reactors == 1
    await store.remove_reaction(db, 100, 1, "🔥")
    assert (await got(db, 100)).reactors == 0


async def test_clear(db):
    await store.add_reaction(db, 100, 5, 1, "😂")
    await store.add_reaction(db, 100, 5, 2, "🔥")
    await store.clear_reactions(db, 100, "🔥")
    assert (await got(db, 100)).reactors == 1
    await store.clear_reactions(db, 100)
    assert (await got(db, 100)).reactors == 0


async def test_stats_skip_boarded_unreacted_and_the_post_itself(db):
    for mid, n in ((1, 2), (2, 4), (3, 4), (4, 6), (5, 50), (6, 9)):
        await store.replace_reactions(db, mid, 5, [(u, "x") for u in range(n)])
    await store.replace_reactions(db, 7, 5, [])  # all reactions removed: not history
    assert await store.claim(db, 5)  # boarded: not history
    s = await store.stats(db, excluding=6, since_message_id=0)
    assert s.count == 4 and s.mean == 4 and s.std == pytest.approx(2**0.5)


async def test_stats_only_count_posts_since_the_window_start(db):
    for mid, n in ((1, 40), (10, 2), (11, 4)):
        await store.replace_reactions(db, mid, 5, [(u, "x") for u in range(n)])
    s = await store.stats(db, excluding=0, since_message_id=10)
    assert s.count == 2 and s.mean == 3


async def test_claim_once_and_release(db):
    await store.add_reaction(db, 100, 5, 1, "😂")
    assert await store.claim(db, 100)
    assert not await store.claim(db, 100)
    await store.release(db, 100)
    assert not (await got(db, 100)).boarded
    assert await store.claim(db, 100)


async def test_forget_returns_board_messages(db):
    await store.add_reaction(db, 100, 5, 1, "😂")
    await store.add_reaction(db, 200, 5, 1, "😂")
    await store.claim(db, 100)
    await store.set_board_messages(db, 100, 901, 902)
    assert sorted(await store.forget(db, [100, 200, 300])) == [901, 902]
    assert await store.get(db, 100) is None and await store.get(db, 200) is None
    assert await db.fetchall("SELECT * FROM board_reactions") == []
    assert await store.forget(db, []) == []


async def test_prune_keeps_counts(db):
    await store.add_reaction(db, 100, 5, 1, "😂")
    await store.add_reaction(db, 900, 5, 1, "😂")
    await store.prune_reactions(db, 500)
    rows = await db.fetchall("SELECT message_id FROM board_reactions")
    assert [r["message_id"] for r in rows] == [900]
    assert (await got(db, 100)).reactors == 1
