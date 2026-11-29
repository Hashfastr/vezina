from vezina.games import live_posts
from vezina.games.live_posts import LivePost


async def test_save_load_and_upsert(db):
    assert await live_posts.load(db, 1) == {}
    await live_posts.save(db, 1, "goal:1:1-0", LivePost(10, "a", "https://gif"))
    await live_posts.save(db, 2, "goal:1:1-0", LivePost(11, "x", None))
    await live_posts.save(db, 1, "goal:1:1-0", LivePost(10, "b", "https://gif"))
    assert await live_posts.load(db, 1) == {"goal:1:1-0": LivePost(10, "b", "https://gif")}


async def test_retire_frees_the_fingerprint_and_keeps_the_post(db):
    post = LivePost(10, "overturned", None)
    await live_posts.save(db, 1, "goal:1:1-0", LivePost(10, "a", "https://gif"))
    await live_posts.retire(db, 1, "goal:1:1-0", post)
    assert await live_posts.load(db, 1) == {"goal:1:1-0#10": post}


async def test_move_swaps_and_shifts_fingerprints(db):
    a, b, c = LivePost(1, "a", None), LivePost(2, "b", None), LivePost(3, "c", None)
    await live_posts.save(db, 1, "goal:2:1-1", a)
    await live_posts.save(db, 1, "goal:2:2-1", b)
    await live_posts.save(db, 1, "pp:1:EDM:05:00", c)
    await live_posts.move(
        db,
        1,
        {
            "goal:2:1-1": "goal:2:2-1",
            "goal:2:2-1": "goal:2:1-1",
            "pp:1:EDM:05:00": "pp:1:EDM:05:10",
        },
    )
    assert await live_posts.load(db, 1) == {
        "goal:2:2-1": a,
        "goal:2:1-1": b,
        "pp:1:EDM:05:10": c,
    }
