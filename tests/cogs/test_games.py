from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from vezina.bot import Vezina
from vezina.cogs import games as cog_mod
from vezina.config import Config
from vezina.games import store
from vezina.games.store import GameRow
from vezina.nhl.models import ScheduledGame

START = datetime(2026, 11, 22, 0, 0, tzinfo=UTC)


async def get_row(db, game_id: int) -> GameRow:
    row = await store.get(db, game_id)
    assert row is not None
    return row


def at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


class FakeGuild:
    def __init__(self) -> None:
        self.ids = count(100)
        self.games = MagicMock(spec=discord.CategoryChannel)
        self.games.name = "Games"
        self.games.overwrites = {"everyone": "verified-only"}
        self.categories = [self.games]
        self.channels: dict[int, MagicMock] = {}
        self.create_text_channel = AsyncMock(side_effect=self._make(discord.TextChannel))
        self.create_voice_channel = AsyncMock(side_effect=self._make(discord.VoiceChannel))

    def _make(self, cls):
        def create(name, **kwargs):
            ch = MagicMock(spec=cls)
            ch.id, ch.name, ch.category = next(self.ids), name, kwargs["category"]
            ch.create_webhook = AsyncMock(return_value=SimpleNamespace(url=f"https://hook/{ch.id}"))
            self.channels[ch.id] = ch
            return ch

        return create

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)


@pytest.fixture
def env(db, monkeypatch):
    guild = FakeGuild()
    nhl = SimpleNamespace(
        schedule=AsyncMock(return_value=[]),
        standings=AsyncMock(return_value=[]),
        landing=AsyncMock(return_value={}),
        play_by_play=AsyncMock(),
    )
    live = SimpleNamespace(forget=MagicMock())
    bot = SimpleNamespace(
        config=Config(), db=db, nhl=nhl, guilds=[guild], get_cog={"Live": live}.get
    )
    mocks = SimpleNamespace(
        send=AsyncMock(), delete=AsyncMock(), archive=AsyncMock(), guild=guild, nhl=nhl, live=live
    )
    monkeypatch.setattr(cog_mod, "send_webhook", mocks.send)
    monkeypatch.setattr(cog_mod, "delete_webhook", mocks.delete)
    monkeypatch.setattr(cog_mod, "archive_channel", mocks.archive)
    return cog_mod.Games(cast(Vezina, bot)), mocks


def scheduled(state="FUT", schedule_state="OK", game_id=1):
    return [ScheduledGame(game_id, "EDM", "CAR", START, state, schedule_state)]


async def test_full_lifecycle_is_idempotent(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("FUT")

    await cog.schedule_tick(at(-31))
    assert (await get_row(db, 1)).state == "scheduled"
    m.guild.create_text_channel.assert_not_awaited()

    await cog.schedule_tick(at(-30))
    await cog.schedule_tick(at(-20))
    row = await get_row(db, 1)
    assert row.state == "open"
    m.guild.create_text_channel.assert_awaited_once()
    m.guild.create_voice_channel.assert_awaited_once()
    text_call = m.guild.create_text_channel.await_args
    assert text_call.args == ("edm-at-car",)
    assert text_call.kwargs["category"] is m.guild.games
    assert text_call.kwargs["overwrites"] == m.guild.games.overwrites
    assert row.webhook_url == f"https://hook/{row.text_channel_id}"
    m.send.assert_awaited_once()
    assert m.send.await_args.args[1] == row.webhook_url
    assert m.send.await_args.kwargs["file"].filename == "pregame.png"  # stats on the image

    m.nhl.schedule.return_value = scheduled("LIVE")
    await cog.schedule_tick(at(1))
    assert (await get_row(db, 1)).state == "live"

    handler = AsyncMock()
    cog.live_handlers.append(handler)
    m.nhl.play_by_play.return_value = SimpleNamespace(state="LIVE")
    await cog.live_tick(at(60))
    m.nhl.play_by_play.return_value = SimpleNamespace(state="OFF")
    await cog.live_tick(at(150))
    assert handler.await_count == 2
    row = await get_row(db, 1)
    assert row.state == "final" and row.final_at == at(150)

    m.nhl.schedule.return_value = scheduled("OFF")
    await cog.schedule_tick(at(179))
    m.archive.assert_not_awaited()
    await cog.schedule_tick(at(180))
    await cog.schedule_tick(at(200))
    await cog.live_tick(at(200))
    archived = [c.args[1].id for c in m.archive.await_args_list]
    assert archived == [row.text_channel_id, row.voice_channel_id]
    m.delete.assert_awaited_once()
    row = await get_row(db, 1)
    assert row.state == "archived" and row.webhook_url is None
    assert handler.await_count == 2
    m.guild.create_text_channel.assert_awaited_once()


async def test_first_seen_live_opens_and_marks_live(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("LIVE")
    await cog.schedule_tick(at(45))
    assert (await get_row(db, 1)).state == "live"
    m.guild.create_text_channel.assert_awaited_once()


async def test_first_seen_final_is_archived_without_channels(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("OFF")
    await cog.schedule_tick(at(300))
    assert (await get_row(db, 1)).state == "archived"
    m.guild.create_text_channel.assert_not_awaited()
    m.archive.assert_not_awaited()


async def test_postponed_games_are_not_tracked(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("FUT", "PPD")
    await cog.schedule_tick(at(0))
    assert await store.get(db, 1) is None


async def test_missing_games_category_is_logged_and_retried(env, db):
    cog, m = env
    m.guild.categories = []
    m.nhl.schedule.return_value = scheduled("FUT")
    await cog.schedule_tick(at(-10))  # must not raise
    assert (await get_row(db, 1)).state == "scheduled"
    m.guild.categories = [m.guild.games]
    await cog.schedule_tick(at(-9))
    assert (await get_row(db, 1)).state == "open"


async def test_partial_open_resumes_without_duplicates(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("FUT")
    m.send.side_effect = [RuntimeError("discord down"), None]
    await cog.schedule_tick(at(-30))
    assert (await get_row(db, 1)).state == "scheduled"
    await cog.schedule_tick(at(-29))
    assert (await get_row(db, 1)).state == "open"
    m.guild.create_text_channel.assert_awaited_once()
    m.guild.create_voice_channel.assert_awaited_once()
    assert m.send.await_count == 2


async def test_pregame_survives_nhl_errors(env):
    cog, m = env
    m.nhl.standings.side_effect = RuntimeError("x")
    m.nhl.landing.side_effect = RuntimeError("y")
    row = SimpleNamespace(game_id=1, away="EDM", home="CAR", start_utc=START)
    embed, image = await cog.pregame(row)
    assert embed.title == "Edmonton Oilers @ Carolina Hurricanes"
    assert image is not None and image.filename == "pregame.png"
    assert embed.image.url == "attachment://pregame.png"


async def test_live_handler_errors_do_not_stop_finalising(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("LIVE")
    await cog.schedule_tick(at(10))
    cog.live_handlers.append(AsyncMock(side_effect=RuntimeError("boom")))
    m.nhl.play_by_play.return_value = SimpleNamespace(state="FINAL")
    await cog.live_tick(at(150))
    assert (await get_row(db, 1)).state == "final"


async def test_force_open_new_game_uses_landing(env, db, nhl_fixture):
    cog, m = env
    m.nhl.landing.return_value = nhl_fixture("landing_pre")
    msg = await cog.force_open(2026020373)
    assert "car-at-nyr" in msg
    assert (await get_row(db, 2026020373)).state == "open"
    assert "already" in await cog.force_open(2026020373)


async def test_force_open_reopens_archived_game(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("OFF")
    await cog.schedule_tick(at(300))
    # leftovers of the first run of the game
    await db.execute(
        "UPDATE games SET last_sort_order = 900, summary_posted = 1, "
        "intermission_period = 2, intermission_ends = 'x' WHERE game_id = 1"
    )
    await db.execute(
        "INSERT INTO live_posts (game_id, fingerprint, message_id, signature) "
        "VALUES (1, 'start:1', 5, 'start:1')"
    )
    await db.kv_set("topic:1", '{"text": "Final", "at": null}')
    m.live.forget.reset_mock()
    await cog.force_open(1)
    assert await db.kv_get("topic:1") is None
    m.live.forget.assert_called_once_with(1)
    row = await get_row(db, 1)
    assert row.state == "open" and row.text_channel_id is not None
    assert row.last_sort_order == -1
    raw = await db.fetchone("SELECT * FROM games WHERE game_id = 1")
    assert raw["summary_posted"] == 0 and raw["intermission_period"] is None
    assert await db.fetchall("SELECT * FROM live_posts WHERE game_id = 1") == []


async def test_game_open_command_reports_errors(env):
    cog, m = env
    m.nhl.landing.side_effect = RuntimeError("404")
    interaction = SimpleNamespace(
        response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock())
    )
    await cog.game_open.callback(cog, interaction, 42)
    assert "Could not open game 42" in interaction.followup.send.await_args.args[0]


def test_command_group():
    assert cog_mod.Games.game.name == "game"
    assert [c.name for c in cog_mod.Games.game.commands] == ["open"]


async def test_final_games_keep_getting_slow_updates_until_archived(env, db):
    """Late assists / a late game-end play still reach the live handlers after final."""
    cog, m = env
    m.nhl.schedule.return_value = scheduled("LIVE")
    await cog.schedule_tick(at(-30))
    await cog.schedule_tick(at(1))
    handler = AsyncMock()
    cog.live_handlers.append(handler)
    m.nhl.play_by_play.return_value = SimpleNamespace(state="OFF")
    await cog.live_tick(at(150))
    assert (await get_row(db, 1)).state == "final"
    assert handler.await_count == 1

    await cog.live_tick(at(150.5))  # within FINAL_POLL: skipped
    assert handler.await_count == 1
    await cog.live_tick(at(151.5))
    assert handler.await_count == 2
    assert (await get_row(db, 1)).state == "final"


async def test_archiving_drops_live_posts(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("LIVE")
    await cog.schedule_tick(at(-30))
    await cog.schedule_tick(at(1))
    await db.execute(
        "INSERT INTO live_posts (game_id, fingerprint, message_id, signature) "
        "VALUES (1, 'goal:1:1-0', 5, 's')"
    )
    await db.kv_set("topic:1", '{"text": "P3", "at": null}')
    m.nhl.schedule.return_value = scheduled("OFF")
    await cog.schedule_tick(at(150))
    m.live.forget.assert_not_called()
    await cog.schedule_tick(at(300))
    assert (await get_row(db, 1)).state == "archived"
    assert await db.fetchall("SELECT * FROM live_posts") == []
    assert await db.kv_get("topic:1") is None
    m.live.forget.assert_called_once_with(1)


async def test_game_open_suggests_games(db):
    from datetime import UTC, datetime, timedelta

    start = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    await db.execute(
        "INSERT INTO games (game_id, away, home, start_utc, state) "
        "VALUES (7, 'TOR', 'MTL', ?, 'scheduled')",
        (start,),
    )
    cog = cog_mod.Games.__new__(cog_mod.Games)
    cog.bot = cast(Any, SimpleNamespace(db=db))
    found = await cast(Any, cog).game_open_autocomplete(cast(Any, None), "leafs")
    assert [c.value for c in found] == [7] and found[0].name.startswith("TOR @ MTL · ")
