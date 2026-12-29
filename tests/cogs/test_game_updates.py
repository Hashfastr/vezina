import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import discord
import pytest

from tests.fakes import fake_interaction, forbidden, http_error, invoke
from vezina.bot import Vezina
from vezina.cogs import game_updates as mod
from vezina.config import Config
from vezina.games import store
from vezina.games import updates as update_subs
from vezina.games.command_texts import UPDATES_ELSEWHERE
from vezina.games.lifecycle import State
from vezina.games.store import GameRow
from vezina.nhl.models import ScheduledGame

START = datetime(2026, 11, 22, tzinfo=UTC)
GAME = 1
CHANNEL = 999
TITLE = "Edmonton Oilers @ Carolina Hurricanes"


def dm_target(uid: int, fail: Exception | None = None) -> Any:
    """A member whose DMs (`send`, and their DM channel's) fail with `fail`."""
    send = AsyncMock(side_effect=fail)
    return SimpleNamespace(
        id=uid, send=send, create_dm=AsyncMock(return_value=SimpleNamespace(send=send))
    )


@pytest.fixture
async def env(db):
    await store.upsert(db, ScheduledGame(GAME, "EDM", "CAR", START, "LIVE"))
    await store.update(db, GAME, state=State.LIVE, text_channel_id=CHANNEL)
    members: dict[int, Any] = {}
    guild = SimpleNamespace(id=5, chunked=True, get_member=members.get)
    bot = SimpleNamespace(db=db, config=Config(), guilds=[guild], wait_until_ready=AsyncMock())
    cog = mod.GameUpdates(cast(Vezina, bot))
    return SimpleNamespace(cog=cog, db=db, guild=guild, members=members)


async def row(db) -> GameRow:
    found = await store.get(db, GAME)
    assert found is not None
    return found


async def run_updates(env, user, channel_id=CHANNEL) -> Any:
    inter = fake_interaction(channel_id=channel_id, user=user)
    await invoke(mod.GameUpdates.updates_command, env.cog, inter)
    return inter


def replies(inter) -> list[str]:
    return [content for content, _ in inter.sent]


# --- /updates ----------------------------------------------------------------


async def test_updates_outside_a_game_channel_points_to_them(env):
    inter = await run_updates(env, dm_target(10), channel_id=123)
    assert replies(inter) == [UPDATES_ELSEWHERE]
    assert inter.sent[0][1]["ephemeral"] is True


async def test_updates_turns_on_after_a_confirmation_dm(env):
    user = dm_target(10)
    inter = await run_updates(env, user)
    assert user.send.await_args.args[0] == (
        f"You'll get the {TITLE} goals, power plays, periods and final here, until the "
        "game ends. Run `/updates` in the game channel again to stop them."
    )
    assert replies(inter) == [
        f"Updates for {TITLE} are on: check your DMs. Run `/updates` here again to stop them."
    ]
    assert await update_subs.subscribers(env.db, GAME) == [10]


async def test_updates_again_turns_them_off(env):
    await update_subs.subscribe(env.db, GAME, 10)
    user = dm_target(10)
    inter = await run_updates(env, user)
    assert replies(inter) == [
        f"Updates for {TITLE} stopped. Run `/updates` here again to restart them."
    ]
    user.send.assert_not_awaited()
    assert await update_subs.subscribers(env.db, GAME) == []


async def test_closed_dms_are_told_and_not_subscribed(env):
    inter = await run_updates(env, dm_target(10, forbidden("Cannot send messages to this user")))
    assert replies(inter) == [mod.CANT_DM]
    assert await update_subs.subscribers(env.db, GAME) == []


async def test_a_failed_confirmation_dm_subscribes_nobody(env):
    inter = await run_updates(env, dm_target(10, http_error()))
    assert replies(inter) == [mod.DM_FAILED]
    assert await update_subs.subscribers(env.db, GAME) == []


@pytest.mark.parametrize("state", [State.FINAL, State.ARCHIVED])
async def test_a_finished_game_has_no_updates_to_start(env, state):
    await store.update(env.db, GAME, state=state)
    user = dm_target(10)
    inter = await run_updates(env, user)
    assert replies(inter) == [mod.GAME_OVER]
    user.send.assert_not_awaited()


async def test_a_finished_game_still_lets_a_member_stop(env):
    await update_subs.subscribe(env.db, GAME, 10)
    await store.update(env.db, GAME, state=State.FINAL)
    inter = await run_updates(env, dm_target(10))
    assert "stopped" in replies(inter)[0]
    assert await update_subs.subscribers(env.db, GAME) == []


async def test_member_cap_refuses_another_game(env):
    for game in range(100, 100 + update_subs.MAX_GAMES_PER_MEMBER):
        await update_subs.subscribe(env.db, game, 10)
    user = dm_target(10)
    inter = await run_updates(env, user)
    assert replies(inter) == [
        update_subs.cap_refusal(
            0, update_subs.MAX_GAMES_PER_MEMBER, update_subs.MAX_GAMES_PER_MEMBER
        )
    ]
    user.send.assert_not_awaited()
    assert not await update_subs.subscribed(env.db, GAME, 10)


async def test_game_cap_refuses_another_member(env):
    for uid in range(1000, 1000 + update_subs.MAX_PER_GAME):
        await update_subs.subscribe(env.db, GAME, uid)
    inter = await run_updates(env, dm_target(10))
    assert replies(inter) == [
        update_subs.cap_refusal(update_subs.MAX_PER_GAME, 0, update_subs.MAX_PER_GAME)
    ]
    assert not await update_subs.subscribed(env.db, GAME, 10)


async def test_total_cap_across_games_refuses_another_member(env):
    """Every DM goes through one sender: MAX_TOTAL subscriptions across the games."""
    for uid in range(1000, 1000 + update_subs.MAX_TOTAL):
        await update_subs.subscribe(env.db, 100 + uid % 10, uid)  # other games
    user = dm_target(10)
    inter = await run_updates(env, user)
    assert replies(inter) == [update_subs.cap_refusal(0, 0, update_subs.MAX_TOTAL)]
    user.send.assert_not_awaited()
    assert not await update_subs.subscribed(env.db, GAME, 10)


# --- delivering the live posts --------------------------------------------------


async def test_queued_posts_are_dmed_to_every_subscriber(env):
    for uid in (10, 11):
        env.members[uid] = dm_target(uid)
        await update_subs.subscribe(env.db, GAME, uid)
    embed = discord.Embed(title="EDM POWER PLAY")
    env.cog.queue(await row(env.db), embed, final=False)
    await env.cog.deliver(env.cog.pending.get_nowait())
    for uid in (10, 11):
        call = env.members[uid].send.await_args
        assert call.args[0] == f"**{TITLE}** · <#{CHANNEL}>"
        assert call.kwargs["embed"] is embed
    assert await update_subs.subscribers(env.db, GAME) == [10, 11]  # still on


async def test_the_final_post_ends_the_games_updates(env):
    env.members[10] = dm_target(10)
    await update_subs.subscribe(env.db, GAME, 10)
    await update_subs.subscribe(env.db, 2, 10)  # another game's: kept
    env.cog.queue(await row(env.db), discord.Embed(title="Final"), final=True)
    await env.cog.deliver(env.cog.pending.get_nowait())
    content = env.members[10].send.await_args.args[0]
    assert content == f"**{TITLE}** · <#{CHANNEL}>\n{mod.FINAL_NOTE}"
    assert await update_subs.subscribers(env.db, GAME) == []
    assert await update_subs.subscribers(env.db, 2) == [10]


async def test_closed_dms_drop_the_member_without_retrying(env):
    env.members[10] = dm_target(10, forbidden("Cannot send messages to this user"))
    env.members[11] = dm_target(11)
    for uid in (10, 11):
        await update_subs.subscribe(env.db, GAME, uid)
    item = mod.Mirrored(await row(env.db), discord.Embed(), final=False)
    await env.cog.deliver(item)
    env.members[11].send.assert_awaited_once()  # the others still get it
    assert await update_subs.subscribers(env.db, GAME) == [11]
    await env.cog.deliver(item)
    env.members[10].send.assert_awaited_once()  # never tried again


async def test_other_dm_failures_keep_the_member(env):
    env.members[10] = dm_target(10, http_error())
    await update_subs.subscribe(env.db, GAME, 10)
    await env.cog.deliver(mod.Mirrored(await row(env.db), discord.Embed(), final=False))
    assert await update_subs.subscribers(env.db, GAME) == [10]


async def test_a_member_who_left_is_dropped_once_the_member_list_is_loaded(env):
    await update_subs.subscribe(env.db, GAME, 10)
    item = mod.Mirrored(await row(env.db), discord.Embed(), final=False)
    env.guild.chunked = False  # still loading: maybe just not cached yet
    await env.cog.deliver(item)
    assert await update_subs.subscribers(env.db, GAME) == [10]
    env.guild.chunked = True
    await env.cog.deliver(item)
    assert await update_subs.subscribers(env.db, GAME) == []


async def test_a_full_queue_drops_the_post(env, caplog):
    game = await row(env.db)
    for _ in range(mod.QUEUE_MAX):
        env.cog.queue(game, discord.Embed(), final=False)
    env.cog.queue(game, discord.Embed(), final=False)  # never waits
    assert env.cog.pending.qsize() == mod.QUEUE_MAX
    assert "queue full" in caplog.text


async def test_a_full_queue_still_takes_the_final_which_ends_the_updates(env):
    """The final's end of the subscriptions is never dropped with a post."""
    env.members[10] = dm_target(10)
    await update_subs.subscribe(env.db, GAME, 10)
    game = await row(env.db)
    for _ in range(mod.QUEUE_MAX):
        env.cog.queue(game, discord.Embed(), final=False)
    env.cog.queue_note(game, "dropped")  # notes are dropped like posts
    env.cog.queue(game, discord.Embed(title="Final"), final=True)
    assert env.cog.pending.qsize() == mod.QUEUE_MAX + 1
    while not env.cog.pending.empty():
        await env.cog.deliver(env.cog.pending.get_nowait())
    assert env.members[10].send.await_args.kwargs["embed"].title == "Final"
    assert await update_subs.subscribers(env.db, GAME) == []


async def test_the_final_ends_the_updates_even_if_sending_fails(env, monkeypatch):
    env.members[10] = dm_target(10)
    await update_subs.subscribe(env.db, GAME, 10)
    monkeypatch.setattr(env.cog, "send", AsyncMock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        await env.cog.deliver(mod.Mirrored(await row(env.db), discord.Embed(), final=True))
    assert await update_subs.subscribers(env.db, GAME) == []


async def test_each_subscribers_dm_channel_is_opened_once(env):
    """discord.py keeps 128 DM channels; reopening one per DM is rate-limited."""
    env.members[10] = dm_target(10)
    await update_subs.subscribe(env.db, GAME, 10)
    item = mod.Mirrored(await row(env.db), discord.Embed(), final=False)
    for _ in range(3):
        await env.cog.deliver(item)
    env.members[10].create_dm.assert_awaited_once()
    assert env.members[10].send.await_count == 3


async def test_the_final_forgets_dm_channels_no_longer_needed(env):
    for uid in (10, 11):
        env.members[uid] = dm_target(uid)
        await update_subs.subscribe(env.db, GAME, uid)
    await update_subs.subscribe(env.db, 2, 11)  # still gets another game's
    await env.cog.deliver(mod.Mirrored(await row(env.db), discord.Embed(), final=True))
    assert set(env.cog.dm_channels) == {11}


async def test_closed_dms_forget_the_dm_channel(env):
    env.members[10] = dm_target(10, forbidden("Cannot send messages to this user"))
    await update_subs.subscribe(env.db, GAME, 10)
    await env.cog.deliver(mod.Mirrored(await row(env.db), discord.Embed(), final=False))
    assert env.cog.dm_channels == {}


async def test_a_note_is_dmed_under_the_game_title(env):
    env.members[10] = dm_target(10)
    await update_subs.subscribe(env.db, GAME, 10)
    env.cog.queue_note(await row(env.db), "❌ No goal: the goal was taken back.")
    await env.cog.deliver(env.cog.pending.get_nowait())
    call = env.members[10].send.await_args
    assert call.args == (f"**{TITLE}** · <#{CHANNEL}>\n❌ No goal: the goal was taken back.",)
    assert "embed" not in call.kwargs


async def test_one_log_line_per_post_not_per_dm(env, caplog):
    caplog.set_level(logging.DEBUG)
    for uid in (10, 11, 12):
        env.members[uid] = dm_target(uid, http_error() if uid == 12 else None)
        await update_subs.subscribe(env.db, GAME, uid)
    await env.cog.deliver(mod.Mirrored(await row(env.db), discord.Embed(), final=False))
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert infos == [f"game {GAME} post DMed to 2 of 3 subscribers"]


async def test_the_worker_sends_in_order_and_survives_a_failure(env, monkeypatch):
    env.members[10] = dm_target(10)
    await update_subs.subscribe(env.db, GAME, 10)
    game = await row(env.db)
    real = env.cog.deliver
    calls = 0

    async def deliver(item):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        await real(item)

    monkeypatch.setattr(env.cog, "deliver", deliver)
    for title in ("lost", "first", "second"):
        env.cog.queue(game, discord.Embed(title=title), final=False)
    await env.cog.cog_load()
    # real time, bounded: aiosqlite answers from its own thread, so a fixed
    # number of event-loop yields can run out before it does
    async with asyncio.timeout(5):
        while env.members[10].send.await_count < 2:
            await asyncio.sleep(0.01)
    await env.cog.cog_unload()
    sent = [c.kwargs["embed"].title for c in env.members[10].send.await_args_list]
    assert sent == ["first", "second"]
