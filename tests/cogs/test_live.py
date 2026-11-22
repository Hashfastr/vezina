from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from vezina.cogs import live as live_mod
from vezina.config import Config
from vezina.games import store
from vezina.nhl.models import PlayByPlay, ScheduledGame

START = datetime(2026, 11, 22, tzinfo=UTC)


@pytest.fixture
def pbp(nhl_fixture):
    return PlayByPlay.from_api(nhl_fixture("pbp_final"))


@pytest.fixture
async def env(db, monkeypatch):
    games = SimpleNamespace(live_handlers=[])
    cogs = {"Games": games}
    bot = SimpleNamespace(config=Config(), db=db, get_cog=cogs.get)
    send = AsyncMock()
    monkeypatch.setattr(live_mod, "send_webhook", send)
    await store.upsert(db, ScheduledGame(1, "EDM", "CAR", START, "LIVE"))
    await store.update(db, 1, webhook_url="https://hook/1")
    return SimpleNamespace(cog=live_mod.Live(bot), games=games, cogs=cogs, send=send, db=db)


async def last(db):
    return (await store.get(db, 1)).last_sort_order


async def resume_from(db, sort_order):
    await live_mod.save_sort_order(db, 1, sort_order)
    return await store.get(db, 1)


async def test_registration_is_idempotent(env):
    await env.cog.cog_load()
    await env.cog.on_ready()
    assert env.games.live_handlers == [env.cog.handle]
    await env.cog.cog_unload()
    assert env.games.live_handlers == []


async def test_registers_later_when_games_missing(env):
    del env.cogs["Games"]
    await env.cog.cog_load()
    env.cogs["Games"] = env.games
    await env.cog.on_ready()
    assert env.games.live_handlers == [env.cog.handle]


async def test_handler_posts_and_persists(env, pbp):
    await env.db.execute("INSERT INTO team_gifs VALUES ('CAR', 'win', 'https://gif/car-win')")
    await env.cog.handle(await resume_from(env.db, 700), pbp)
    # 713, 773, 783 power plays; 804 goal; 835 period end; 839 game end
    assert env.send.await_count == 6
    assert env.send.await_args_list[0].args[1] == "https://hook/1"
    embeds = [c.kwargs["embed"] for c in env.send.await_args_list]
    assert embeds[3].title == "🚨 CAR PP GOAL!"
    assert embeds[3].image.url == Config().games.placeholder_gif
    assert embeds[-1].title == "🏆 CAR WIN!"
    assert embeds[-1].image.url == "https://gif/car-win"
    assert await last(env.db) == pbp.plays[-1].sort_order

    env.send.reset_mock()
    await env.cog.handle(await store.get(env.db, 1), pbp)
    env.send.assert_not_awaited()


async def test_failed_post_stops_advancing(env, pbp):
    env.send.side_effect = [None, None, RuntimeError("discord down")]
    await env.cog.handle(await resume_from(env.db, 700), pbp)
    assert await last(env.db) == 773  # 713 and 773 posted; 783 failed

    env.send.side_effect = None
    env.send.reset_mock()
    await env.cog.handle(await store.get(env.db, 1), pbp)
    assert env.send.await_count == 4  # resumes at 783, nothing repeated


async def test_catch_up_posts_summary_and_goals(env, pbp):
    await env.cog.handle(await store.get(env.db, 1), pbp)
    titles = [c.kwargs["embed"].title for c in env.send.await_args_list]
    assert titles[0] == "⏩ Catching up"
    assert len(titles) == 1 + 11 + 1
    assert titles[-1] == "🏆 CAR WIN!"
    assert await last(env.db) == pbp.plays[-1].sort_order


async def test_no_webhook_does_nothing(env, pbp):
    await store.update(env.db, 1, webhook_url=None)
    await env.cog.handle(await store.get(env.db, 1), pbp)
    env.send.assert_not_awaited()
    assert await last(env.db) == -1
