from vezina.games import updates


def test_cap_refusal_allows_under_every_cap():
    under = (updates.MAX_PER_GAME - 1, updates.MAX_GAMES_PER_MEMBER - 1, updates.MAX_TOTAL - 1)
    assert updates.cap_refusal(*under) is None


def test_cap_refusal_names_the_member_cap_first():
    text = updates.cap_refusal(
        updates.MAX_PER_GAME, updates.MAX_GAMES_PER_MEMBER, updates.MAX_TOTAL
    )
    assert text is not None
    assert f"updates for {updates.MAX_GAMES_PER_MEMBER} games" in text


def test_cap_refusal_for_a_full_game():
    text = updates.cap_refusal(updates.MAX_PER_GAME, 0, updates.MAX_TOTAL)
    assert text is not None
    assert f"{updates.MAX_PER_GAME} members" in text


def test_cap_refusal_for_the_total_across_games():
    text = updates.cap_refusal(0, 0, updates.MAX_TOTAL)
    assert text == (
        f"Updates already go to {updates.MAX_TOTAL} members across the games, the most the "
        "bot sends. Follow along in this channel instead."
    )


async def test_subscribe_toggle_and_counts(db):
    await updates.subscribe(db, 1, 10)
    await updates.subscribe(db, 1, 10)  # twice: one row
    await updates.subscribe(db, 1, 11)
    await updates.subscribe(db, 2, 10)
    assert await updates.subscribed(db, 1, 10)
    assert await updates.subscribers(db, 1) == [10, 11]
    assert await updates.game_members(db, 1) == 2
    assert await updates.member_games(db, 10) == 2
    assert await updates.total(db) == 3

    assert await updates.unsubscribe(db, 1, 10) is True
    assert await updates.unsubscribe(db, 1, 10) is False
    assert not await updates.subscribed(db, 1, 10)
    assert await updates.member_games(db, 10) == 1


async def test_end_stops_only_that_games_updates(db):
    await updates.subscribe(db, 1, 10)
    await updates.subscribe(db, 1, 11)
    await updates.subscribe(db, 2, 10)
    assert await updates.end(db, 1) == 2
    assert await updates.subscribers(db, 1) == []
    assert await updates.subscribers(db, 2) == [10]


async def test_end_member_stops_only_that_members_updates(db):
    await updates.subscribe(db, 1, 10)
    await updates.subscribe(db, 2, 10)
    await updates.subscribe(db, 1, 11)
    assert await updates.end_member(db, 10) == 2
    assert await updates.member_games(db, 10) == 0
    assert await updates.subscribers(db, 1) == [11]
