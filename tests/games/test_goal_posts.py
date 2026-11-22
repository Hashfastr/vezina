from vezina.games import goal_posts
from vezina.games.goal_posts import GoalPost


async def test_save_load_and_upsert(db):
    assert await goal_posts.load(db, 1) == {}
    await goal_posts.save(db, 1, 244, GoalPost(10, "a", "https://gif"))
    await goal_posts.save(db, 2, 244, GoalPost(11, "x", None))
    await goal_posts.save(db, 1, 244, GoalPost(10, "b", "https://gif"))
    assert await goal_posts.load(db, 1) == {244: GoalPost(10, "b", "https://gif")}
