from vezina.games import live_posts
from vezina.games.live_posts import LivePost


async def test_save_load_and_upsert(db):
    assert await live_posts.load(db, 1) == {}
    await live_posts.save(db, 1, "goal:1:1-0", LivePost(10, "a", "https://gif"))
    await live_posts.save(db, 2, "goal:1:1-0", LivePost(11, "x", None))
    await live_posts.save(db, 1, "goal:1:1-0", LivePost(10, "b", "https://gif"))
    assert await live_posts.load(db, 1) == {"goal:1:1-0": LivePost(10, "b", "https://gif")}
