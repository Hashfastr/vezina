import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.fakes import fake_interaction, invoke_checked, member
from vezina.bot import Vezina
from vezina.cogs import game_sim as cog_mod
from vezina.config import Config
from vezina.games import store
from vezina.nhl.models import PlayByPlay, ScheduledGame


def _photo() -> bytes:
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGBA", (40, 40), (200, 200, 200, 255)).save(out, format="PNG")
    return out.getvalue()


@pytest.fixture
async def env(db, nhl_fixture, monkeypatch):
    pbp = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    channel = SimpleNamespace(
        id=50,
        name="game-sim",
        category=None,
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
        shift_charts=AsyncMock(return_value=nhl_fixture("shiftcharts_final")),
        headshot=AsyncMock(return_value=_photo()),
    )
    bot = SimpleNamespace(db=db, nhl=nhl, config=Config(), odds_db=None)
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
    return fake_interaction(
        user=user or member(1, "Moderator"), guild=env.guild, client=env.cog.bot
    )


async def invoke(command, cog, inter, **kwargs):
    """Run a /gamesim command as Discord would: its checks (moderators only) first."""
    await invoke_checked(command, cog, inter, **kwargs)


async def test_full_simulation(env, monkeypatch):
    from vezina.games import render

    briefs = []
    real = render.render_brief
    monkeypatch.setattr(render, "render_brief", lambda b, *a: briefs.append(b) or real(b, *a))
    inter = interaction(env)
    await env.cog.start.callback(env.cog, inter, game_id=42, delay=0)
    await env.cog.task
    assert env.nhl.play_by_play.await_args_list[0].args == (42,)
    calls = env.send.await_args_list
    embeds = [c.kwargs["embed"] for c in calls]
    # pre-game, every event but the game-ending end of the 3rd, the summary
    assert len(embeds) == 1 + 28 + 1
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
    # the 1st's and 2nd's ends carry their cards, with the period's time on ice
    ends = [c for c in calls if (c.kwargs["embed"].title or "").startswith("End of")]
    assert [c.kwargs["embed"].title for c in ends] == ["End of 1st", "End of 2nd"]
    assert [c.kwargs["embed"].image.url for c in ends] == ["attachment://period.png"] * 2
    assert all(c.kwargs["embed"].description is None for c in ends)  # the image has the score
    assert all("time on ice" in c.kwargs["file"].description for c in ends)
    # the summary is the end-of-game card, in place of the end of the 3rd
    assert embeds[-1].title == "Game summary: EDM at CAR"
    assert calls[-1].kwargs["file"].filename == "final.png"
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
    assert env.nhl.play_by_play.await_args_list[0].args == (5,)


async def test_refusals(env):
    for command, kwargs in (
        (env.cog.start, {"game_id": 1, "delay": 0}),
        (env.cog.stop, {}),
        (env.cog.clear, {}),
    ):
        inter = interaction(env, member(2))
        await invoke(command, env.cog, inter, **kwargs)
        assert "Only server moderators" in inter.response.send_message.await_args.args[0]
    assert env.cog.task is None
    env.channel.purge.assert_not_awaited()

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


async def test_clear_leaves_an_archived_namesake_alone(env):
    """After archiving #game-sim and /setup, only the live one is purged: the
    archived copy keeps its history."""
    archived = SimpleNamespace(
        name="game-sim", category=SimpleNamespace(name="Archive"), purge=AsyncMock()
    )
    env.guild.text_channels.insert(0, archived)
    await env.cog.clear.callback(env.cog, interaction(env))
    archived.purge.assert_not_awaited()
    env.channel.purge.assert_awaited_once()


async def test_clear_refusals(env):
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
    monkeypatch.setattr(render, "render_brief", lambda b, *a: briefs.append(b) or real(b, *a))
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


async def test_deleted_webhook_is_forgotten_so_the_next_run_makes_one(env):
    import discord

    env.send.side_effect = discord.NotFound(
        cast(Any, SimpleNamespace(status=404, reason="x")), "gone"
    )
    await env.cog.run(env.channel, env.pbp, 0)  # logged, not raised
    assert await env.db.kv_get(cog_mod.WEBHOOK_KEY) is None
    env.send.side_effect = None
    env.send.reset_mock()
    await env.cog.run(env.channel, env.pbp, 0)
    assert env.channel.create_webhook.await_count == 2
    assert env.send.await_count == 1 + 28 + 1  # the end of the 3rd: the summary instead


async def loaded_commands(config: Config) -> set[str]:
    import discord
    from discord.ext import commands

    bot: Any = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    bot.config = config
    await cog_mod.setup(bot)
    return {c.name for c in bot.tree.get_commands()}


async def test_gamesim_is_registered_only_in_debug_mode():
    from dataclasses import replace

    cfg = Config()
    assert cfg.bot.debug is False
    assert "gamesim" not in await loaded_commands(cfg)
    assert "gamesim" in await loaded_commands(replace(cfg, bot=replace(cfg.bot, debug=True)))


async def test_an_incomplete_summary_is_not_posted(env):
    """As live: no text summary in place of an incomplete card; the note is
    for the moderators running the simulation."""
    env.nhl.headshot.return_value = None  # the stars' photos unavailable
    await env.cog.start.callback(env.cog, interaction(env), game_id=42, delay=0)
    await env.cog.task
    titles = [c.kwargs["embed"].title or "" for c in env.send.await_args_list]
    assert not any(t.startswith("Game summary") for t in titles)
    last = env.channel.send.await_args_list[-1].args[0]
    assert last == "🧪 Simulation finished (no game summary: missing star photos)."
