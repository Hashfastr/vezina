from vezina.linkfix import store


async def test_fixed_links_round_trip(db):
    await store.add(db, 100, 1, 10, 5)
    await store.add(db, 101, 1, 11, 5)
    await store.add(db, 200, 2, 10, 6)
    assert await store.author_of(db, 100) == 5
    assert await store.author_of(db, 999) is None
    assert sorted(await store.posts_for(db, [1])) == [(100, 10), (101, 11)]
    assert await store.posts_for(db, []) == []
    await store.remove(db, [100, 200])
    assert await store.posts_for(db, [1, 2]) == [(101, 11)]


async def test_reposts(db):
    await store.add(db, 100, 1, 10, 5)
    await store.add(db, 200, 2, 10, 6)
    found = await store.reposts(db, [100, 200, 300])
    assert found == {100: store.Repost(1, 5), 200: store.Repost(2, 6)}
    assert found[100].original_id == 1 and found[100].author_id == 5
    assert await store.reposts(db, []) == {}
