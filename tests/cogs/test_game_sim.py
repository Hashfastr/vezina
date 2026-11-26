import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest

from vezina.bot import Vezina
from vezina.cogs import game_sim as cog_mod
from vezina.config import Config
from vezina.games import store
from vezina.nhl.models import PlayByPlay, ScheduledGame


def member(uid, *roles):
    return SimpleNamespace(
        id=uid,
        roles=[SimpleNamespace(name=r) for r in roles],
        guild_permissions=SimpleNamespace(manage_guild=False),
    )


@pytest.fixture
async def env(db, nhl_fixture, monkeypatch):
    pbp = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    channel = SimpleNamespace(
        id=50,
        name="game-sim",
        mention="#game-sim",
        send=AsyncMock(),
        purge=AsyncMock(return_value=[object(), object()]),
        create_webhook=AsyncMock(return_value=SimpleNamespace(url="https://hook/sim")),
    )
    guild = SimpleNamespace(text_channels=[channel], emojis=[])
    channel.guild = guild
    nhl = SimpleNamespace(
        play_by_play=AsyncMock(return_value=pbp),
        landing=AsyncMock(return_value=nhl_fixture("landing_final")),
        boxscore=AsyncMock(return_value=nhl_fixture("boxscore_final")),
        standings=AsyncMock(side_effect=httpx.HTTPError("down")),
        club_stats=AsyncMock(side_effect=lambda team: nhl_fixture(f"club_stats_{team}")),
    )
    bot = SimpleNamespace(db=db, nhl=nhl, config=Config())
    send = AsyncMock()
    monkeypatch.setattr(cog_mod, "send_webhook", send)
    return SimpleNamespace(
        cog=cog_mod.GameSim(cast(Vezina, bot)),
        channel=channel,
        guild=guild,
        nhl=nhl,
        send=send,
        pbp=pbp,
        db=db,
    )


def interaction(env, user=None):
    inter = SimpleNamespace(user=user or member(1, "Moderator"), guild=env.guild)
    inter.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
    inter.followup = SimpleNamespace(send=AsyncMock())
    return inter


async def test_full_simulation(env, monkeypatch):
    from vezina.games import render

    briefs = []
    real = render.render_brief
    monkeypatch.setattr(render, "render_brief", lambda b: briefs.append(b) or real(b))
    inter = interaction(env)
    await env.cog.start.callback(env.cog, inter, game_id=42, delay=0)
    await env.cog.task
    env.nhl.play_by_play.assert_awaited_once_with(42)
    embeds = [c.kwargs["embed"] for c in env.send.await_args_list]
    assert len(embeds) == 1 + 29 + 1  # pre-game, every event, summary
    assert embeds[0].title == "Edmonton Oilers @ Carolina Hurricanes"  # pre-game, no standings
    # the stats are drawn as an image, attached to the pre-game post
    assert env.send.await_args_list[0].kwargs["file"].filename == "pregame.png"
    # the final landing has no matchup: season leaders from club stats instead
    (brief,) = briefs
    assert brief.leaders_title == "Skater leaders (season)"
    assert ("Points", "C. McDavid (58)", "S. Aho (33)") in brief.leaders
    assert brief.away.goalies and brief.home.goalies
    assert embeds[1].title == "🏒 Start of 1st"
    assert any("GOAL!" in (e.description or "") for e in embeds)
    assert embeds[-1].title == "Game summary: EDM at CAR"
    assert all(c.args[1] == "https://hook/sim" for c in env.send.await_args_list)
    sent = [c.args[0] for c in env.channel.send.await_args_list]
    assert sent[0].startswith("🧪 **Simulation**") and sent[-1] == "🧪 Simulation finished."
    assert "Simulating EDM at CAR" in inter.followup.send.await_args.args[0]


async def test_defaults_to_latest_finished_game(env):
    t = datetime(2026, 11, 21, tzinfo=UTC)
    await store.upsert(env.db, ScheduledGame(5, "EDM", "CAR", t, "OFF"))
    await store.update(env.db, 5, state="archived")
    await store.upsert(env.db, ScheduledGame(6, "TOR", "MTL", t.replace(day=23), "FUT"))
    assert await cog_mod.default_game(env.db) == 5
    await env.cog.start.callback(env.cog, interaction(env), game_id=None, delay=0)
    await env.cog.task
    env.nhl.play_by_play.assert_awaited_once_with(5)


async def test_refusals(env):
    inter = interaction(env, member(2))
    await env.cog.start.callback(env.cog, inter, game_id=1, delay=0)
    assert "Only server moderators" in inter.response.send_message.await_args.args[0]

    inter = interaction(env)
    await env.cog.start.callback(env.cog, inter, game_id=None, delay=0)
    assert "pass a game_id" in inter.response.send_message.await_args.args[0]

    env.guild.text_channels = []
    inter = interaction(env)
    await env.cog.start.callback(env.cog, inter, game_id=1, delay=0)
    assert "run /setup" in inter.response.send_message.await_args.args[0]


async def test_api_error(env):
    env.nhl.play_by_play.side_effect = httpx.HTTPError("down")
    inter = interaction(env)
    await env.cog.start.callback(env.cog, inter, game_id=1, delay=0)
    assert "Couldn't load" in inter.followup.send.await_args.args[0]
    assert env.cog.task is None


async def test_stop_and_one_at_a_time(env):
    inter = interaction(env)
    await env.cog.start.callback(env.cog, inter, game_id=1, delay=30)
    await asyncio.sleep(0)
    busy = interaction(env)
    await env.cog.start.callback(env.cog, busy, game_id=1, delay=0)
    assert "already running" in busy.response.send_message.await_args.args[0]

    stop = interaction(env)
    await env.cog.stop.callback(env.cog, stop)
    assert stop.response.send_message.await_args.args[0] == "Simulation stopped."
    with pytest.raises(asyncio.CancelledError):
        await env.cog.task
    assert env.channel.send.await_args.args[0] == "🧪 Simulation stopped."

    again = interaction(env)
    await env.cog.stop.callback(env.cog, again)
    assert "No simulation" in again.response.send_message.await_args.args[0]


async def test_clear(env):
    inter = interaction(env)
    await env.cog.clear.callback(env.cog, inter)
    env.channel.purge.assert_awaited_once_with(limit=None, reason=cog_mod.REASON)
    assert inter.followup.send.await_args.args[0] == "Cleared 2 messages from #game-sim."


async def test_clear_refusals(env):
    inter = interaction(env, member(2))
    await env.cog.clear.callback(env.cog, inter)
    assert "Only server moderators" in inter.response.send_message.await_args.args[0]

    await env.cog.start.callback(env.cog, interaction(env), game_id=1, delay=30)
    await asyncio.sleep(0)
    busy = interaction(env)
    await env.cog.clear.callback(env.cog, busy)
    assert "/gamesim stop first" in busy.response.send_message.await_args.args[0]
    env.cog.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await env.cog.task
    env.channel.purge.assert_not_awaited()

    env.guild.text_channels = []
    inter = interaction(env)
    await env.cog.clear.callback(env.cog, inter)
    assert "run /setup" in inter.response.send_message.await_args.args[0]


async def test_sim_without_club_stats_still_posts_pregame(env, monkeypatch):
    from vezina.games import render

    briefs = []
    real = render.render_brief
    monkeypatch.setattr(render, "render_brief", lambda b: briefs.append(b) or real(b))
    env.nhl.club_stats.side_effect = httpx.HTTPError("down")
    await env.cog.play(env.channel, env.pbp, 0)
    pre = env.send.await_args_list[0].kwargs["embed"]
    assert pre.title == "Edmonton Oilers @ Carolina Hurricanes"
    assert briefs[0].leaders == []


async def test_start_suggests_finished_games(db):
    from datetime import UTC, datetime, timedelta

    start = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    await db.execute(
        "INSERT INTO games (game_id, away, home, start_utc, state) "
        "VALUES (8, 'EDM', 'CGY', ?, 'final')",
        (start,),
    )
    cog = cog_mod.GameSim.__new__(cog_mod.GameSim)
    cog.bot = cast(Any, SimpleNamespace(db=db))
    found = await cast(Any, cog).start_autocomplete(cast(Any, None), "oilers")
    assert [c.value for c in found] == [8] and found[0].name.endswith("· final")
