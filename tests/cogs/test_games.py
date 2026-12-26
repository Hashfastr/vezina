from datetime import UTC, date, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import httpx
import pytest

from tests.fakes import fake_interaction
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
        config=Config(),
        db=db,
        nhl=nhl,
        guilds=[guild],
        get_cog={"Live": live}.get,
        dispatch=MagicMock(),
    )
    mocks = SimpleNamespace(
        send=AsyncMock(),
        delete=AsyncMock(),
        archive=AsyncMock(),
        guild=guild,
        nhl=nhl,
        live=live,
        dispatch=bot.dispatch,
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
    m.dispatch.assert_called_once_with(cog_mod.GAME_FINAL, 1)  # parlays settle it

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


def two_live_games() -> list[ScheduledGame]:
    return [
        ScheduledGame(1, "EDM", "CAR", START, "LIVE"),
        ScheduledGame(2, "TOR", "MTL", START, "LIVE"),
    ]


async def test_live_feeds_are_fetched_at_once_outside_the_lock(env, db):
    """G-06: one tick fetches every live game's play-by-play concurrently, without
    retries (the next 5 s poll is the retry) and without holding the lock, so a
    slow NHL API neither stalls the other games' posts nor schedule_tick."""
    import asyncio

    cog, m = env
    m.nhl.schedule.return_value = two_live_games()
    await cog.schedule_tick(at(10))
    both_asked = asyncio.Event()
    asked = []

    async def play_by_play(game_id, **kwargs):
        assert not cog.lock.locked()
        asked.append((game_id, kwargs))
        if len(asked) == 2:
            both_asked.set()
        await asyncio.wait_for(both_asked.wait(), 1)  # sequential fetches would time out
        return SimpleNamespace(state="LIVE")

    m.nhl.play_by_play.side_effect = play_by_play
    handled = []

    async def handler(row, pbp):
        assert cog.lock.locked()  # handlers still run under the lock
        handled.append(row.game_id)

    cog.live_handlers.append(handler)
    await cog.live_tick(at(20))
    assert sorted(asked) == [(1, {"retries": 0}), (2, {"retries": 0})]
    assert sorted(handled) == [1, 2]


async def test_a_failing_feed_only_skips_its_own_game(env, db, caplog):
    """G-06/G-08: a timeout is one warning naming the error (no traceback), a broken
    feed a logged traceback; the other game is still handled and advanced."""
    import logging

    cog, m = env
    m.nhl.schedule.return_value = [*two_live_games(), ScheduledGame(3, "BOS", "NYR", START, "LIVE")]
    await cog.schedule_tick(at(10))
    feeds = {1: httpx.ReadTimeout(""), 2: SimpleNamespace(state="OFF"), 3: KeyError("plays")}

    async def play_by_play(game_id, **kwargs):
        feed = feeds[game_id]
        if isinstance(feed, Exception):
            raise feed
        return feed

    m.nhl.play_by_play.side_effect = play_by_play
    handler = AsyncMock()
    cog.live_handlers.append(handler)
    with caplog.at_level(logging.WARNING, logger="vezina.cogs.games"):
        await cog.live_tick(at(150))
    assert [c.args[0].game_id for c in handler.await_args_list] == [2]
    assert (await get_row(db, 2)).state == "final"
    assert (await get_row(db, 1)).state == "live" == (await get_row(db, 3)).state
    timeout, broken = [r for r in caplog.records if "play-by-play" in r.getMessage()]
    assert timeout.levelno == logging.WARNING and timeout.exc_info is None
    assert "game 1" in timeout.getMessage() and "ReadTimeout('')" in timeout.getMessage()
    assert broken.levelno == logging.ERROR and broken.exc_info is not None
    assert "game 3" in broken.getMessage()


async def test_a_game_archived_while_its_feed_is_fetched_is_left_alone(env, db):
    """The feeds are fetched outside the lock: a game schedule_tick archived in the
    meantime is re-read under the lock and skipped, not handed to the handlers."""
    cog, m = env
    m.nhl.schedule.return_value = scheduled("LIVE")
    await cog.schedule_tick(at(10))

    async def play_by_play(game_id, **kwargs):
        await store.mark_archived(db, game_id)  # what the schedule tick could do now
        return SimpleNamespace(state="OFF")

    m.nhl.play_by_play.side_effect = play_by_play
    handler = AsyncMock()
    cog.live_handlers.append(handler)
    await cog.live_tick(at(150))
    handler.assert_not_awaited()
    row = await get_row(db, 1)
    assert row.state == "archived" and row.final_at is None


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
    interaction = fake_interaction()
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


def http_error(cls, status):
    return cls(SimpleNamespace(status=status, reason="x"), "x")


async def test_voice_failure_part_way_does_not_duplicate_the_text_channel(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("FUT")
    make_voice, calls = m.guild.create_voice_channel.side_effect, count()

    def flaky_voice(name, **kwargs):
        if next(calls) == 0:
            raise RuntimeError("discord down")
        return make_voice(name, **kwargs)

    m.guild.create_voice_channel.side_effect = flaky_voice
    await cog.schedule_tick(at(-30))
    row = await get_row(db, 1)
    assert row.state == "scheduled" and row.text_channel_id is not None
    await cog.schedule_tick(at(-29))
    assert (await get_row(db, 1)).state == "open"
    m.guild.create_text_channel.assert_awaited_once()
    assert m.guild.create_voice_channel.await_count == 2


async def test_a_deleted_text_channel_gets_a_fresh_webhook(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("FUT")
    m.send.side_effect = [RuntimeError("discord down"), None]
    await cog.schedule_tick(at(-30))
    first = await get_row(db, 1)
    del m.guild.channels[cast(int, first.text_channel_id)]  # a moderator deleted it
    await cog.schedule_tick(at(-29))
    row = await get_row(db, 1)
    assert row.state == "open" and row.text_channel_id != first.text_channel_id
    assert row.webhook_url == f"https://hook/{row.text_channel_id}" != first.webhook_url
    assert m.send.await_args.args[1] == row.webhook_url


async def test_a_deleted_webhook_is_replaced_next_tick(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("FUT")
    m.send.side_effect = [http_error(discord.NotFound, 404), None]
    await cog.schedule_tick(at(-30))
    row = await get_row(db, 1)
    assert row.state == "scheduled" and row.webhook_url is None
    await cog.schedule_tick(at(-29))
    assert (await get_row(db, 1)).state == "open"
    text = m.guild.channels[cast(int, row.text_channel_id)]
    assert text.create_webhook.await_count == 2


async def test_a_rejected_pregame_post_does_not_hold_up_the_game(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("FUT")
    m.send.side_effect = http_error(discord.HTTPException, 400)
    await cog.schedule_tick(at(-30))
    assert (await get_row(db, 1)).state == "open"
    m.send.reset_mock(side_effect=True)
    m.send.side_effect = http_error(discord.HTTPException, 503)
    m.nhl.schedule.return_value = scheduled("FUT", game_id=2)
    await cog.schedule_tick(at(-30))
    assert (await get_row(db, 2)).state == "scheduled"  # Discord trouble: retried


async def test_archive_waits_for_the_guild_instead_of_orphaning_channels(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("LIVE")
    await cog.schedule_tick(at(1))
    m.nhl.schedule.return_value = scheduled("OFF")
    await cog.schedule_tick(at(150))
    cog.bot.guilds = []  # e.g. a guild outage
    await cog.schedule_tick(at(200))
    assert (await get_row(db, 1)).state == "final"
    cog.bot.guilds = [m.guild]
    await cog.schedule_tick(at(201))
    assert (await get_row(db, 1)).state == "archived"
    assert m.archive.await_count == 2


async def test_game_postponed_after_opening_reopens_when_rescheduled(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("FUT")
    await cog.schedule_tick(at(-30))
    first = await get_row(db, 1)
    m.nhl.schedule.return_value = scheduled("FUT", "PPD")
    await cog.schedule_tick(at(-20))
    assert (await get_row(db, 1)).state == "archived"
    m.live.forget.assert_called_with(1)

    later = START + timedelta(days=40)
    m.nhl.schedule.return_value = [ScheduledGame(1, "EDM", "CAR", later, "FUT")]
    await cog.schedule_tick(later - timedelta(days=1))
    assert (await get_row(db, 1)).state == "scheduled"
    await cog.schedule_tick(later - timedelta(minutes=30))
    row = await get_row(db, 1)
    assert row.state == "open" and row.text_channel_id != first.text_channel_id
    assert m.guild.create_text_channel.await_count == 2


async def test_replace_webhook_makes_a_new_one_on_the_game_channel(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("FUT")
    await cog.schedule_tick(at(-30))
    row = await get_row(db, 1)
    text = m.guild.channels[cast(int, row.text_channel_id)]
    text.create_webhook.return_value = SimpleNamespace(url="https://hook/new")
    assert await cog.replace_webhook(row) == "https://hook/new"
    assert (await get_row(db, 1)).webhook_url == "https://hook/new"
    assert text.create_webhook.await_count == 2


async def test_replace_webhook_gives_up_when_the_channel_is_gone(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("FUT")
    await cog.schedule_tick(at(-30))
    row = await get_row(db, 1)
    text = m.guild.channels.pop(cast(int, row.text_channel_id))  # a moderator deleted it
    assert await cog.replace_webhook(row) is None
    assert (await get_row(db, 1)).webhook_url is None  # live posts stop for the game
    text.create_webhook.assert_awaited_once()  # only the original

    # still in the cache, but Discord says it's gone
    await store.update(db, 1, webhook_url="https://hook/stale")
    m.guild.channels[text.id] = text
    text.create_webhook.side_effect = http_error(discord.NotFound, 404)
    assert await cog.replace_webhook(row) is None
    assert (await get_row(db, 1)).webhook_url is None


async def test_replace_webhook_other_failures_keep_the_url_for_a_retry(env, db):
    cog, m = env
    m.nhl.schedule.return_value = scheduled("FUT")
    await cog.schedule_tick(at(-30))
    row = await get_row(db, 1)
    text = m.guild.channels[cast(int, row.text_channel_id)]
    text.create_webhook.side_effect = http_error(discord.HTTPException, 503)
    with pytest.raises(discord.HTTPException):
        await cog.replace_webhook(row)
    assert (await get_row(db, 1)).webhook_url == row.webhook_url


async def test_loops_survive_a_failing_tick(env):
    cog, m = env
    m.nhl.schedule.side_effect = RuntimeError("nhl down")
    await cog.schedule_loop.coro(cog)  # logged, not raised: the loop keeps running
    cast(Any, cog).live_tick = AsyncMock(side_effect=RuntimeError("db locked"))
    await cog.live_loop.coro(cog)


# ---- late games crossing midnight Eastern --------------------------------------

LATE = datetime(2026, 11, 22, 3, 0, tzinfo=UTC)  # 22:00 ET on Sat Nov 21
SAT = date(2026, 11, 21)
AFTER_MIDNIGHT_ET = datetime(2026, 11, 22, 6, 0, tzinfo=UTC)  # 01:00 ET Sunday
SUNDAY_NOON_ET = datetime(2026, 11, 22, 17, 0, tzinfo=UTC)


def by_day(today: list[ScheduledGame], yesterday: list[ScheduledGame] | Exception):
    """A schedule() fake: today's for /schedule/now, `yesterday` for a dated call."""

    async def schedule(day=None):
        if day is None:
            return today
        if isinstance(yesterday, Exception):
            raise yesterday
        return yesterday

    return schedule


def late_game(state: str, game_id: int = 7) -> ScheduledGame:
    return ScheduledGame(game_id, "VAN", "SEA", LATE, state)


async def test_late_game_listed_only_in_yesterdays_schedule_is_opened(env, db):
    cog, m = env
    await store.upsert(db, late_game("FUT"))  # stored the evening before; bot then went down
    m.nhl.schedule.side_effect = by_day([], [late_game("LIVE")])
    await cog.schedule_tick(AFTER_MIDNIGHT_ET)
    assert (await get_row(db, 7)).state == "live"
    m.guild.create_text_channel.assert_awaited_once()
    m.nhl.schedule.assert_any_await(SAT)  # the Eastern date, not UTC's (Nov 22)


async def test_late_game_never_stored_is_found_in_the_early_hours(env, db):
    cog, m = env
    m.nhl.schedule.side_effect = by_day([], [late_game("LIVE")])
    await cog.schedule_tick(AFTER_MIDNIGHT_ET)
    assert (await get_row(db, 7)).state == "live"


async def test_pending_game_from_yesterday_is_looked_up_after_the_early_hours(env, db):
    cog, m = env
    await store.upsert(db, late_game("FUT"))
    m.nhl.schedule.side_effect = by_day([], [late_game("OFF")])
    await cog.schedule_tick(SUNDAY_NOON_ET)
    assert (await get_row(db, 7)).state == "archived"  # missed: archived, no channels
    m.guild.create_text_channel.assert_not_awaited()
    m.nhl.schedule.assert_any_await(SAT)


async def test_yesterdays_schedule_failing_does_not_block_today(env, db):
    cog, m = env
    tonight = ScheduledGame(8, "TOR", "MTL", AFTER_MIDNIGHT_ET + timedelta(minutes=20), "FUT")
    m.nhl.schedule.side_effect = by_day([tonight], httpx.HTTPError("down"))
    await cog.schedule_tick(AFTER_MIDNIGHT_ET)
    assert (await get_row(db, 8)).state == "open"


async def test_yesterday_is_not_fetched_when_it_cannot_matter(env, db):
    cog, m = env
    tonight = ScheduledGame(8, "TOR", "MTL", SUNDAY_NOON_ET + timedelta(hours=7), "FUT")
    await store.upsert(db, late_game("OFF"))
    await store.mark_archived(db, 7)  # yesterday's game is over
    m.nhl.schedule.side_effect = by_day([tonight], [late_game("OFF")])
    await cog.schedule_tick(SUNDAY_NOON_ET)
    # a pending game today's schedule still lists doesn't need yesterday's either
    await store.upsert(db, late_game("FUT", game_id=9))
    m.nhl.schedule.side_effect = by_day([tonight, late_game("LIVE", game_id=9)], [])
    await cog.schedule_tick(SUNDAY_NOON_ET)
    assert all(c.args == () for c in m.nhl.schedule.await_args_list)
    assert m.nhl.schedule.await_count == 2


async def test_today_wins_over_yesterday_for_a_game_in_both(env, db, monkeypatch):
    cog, m = env
    upserts = AsyncMock(wraps=store.upsert)
    monkeypatch.setattr(cog_mod.store, "upsert", upserts)
    moved = LATE + timedelta(hours=1)
    m.nhl.schedule.side_effect = by_day(
        [ScheduledGame(7, "VAN", "SEA", moved, "LIVE")], [late_game("FUT")]
    )
    await cog.schedule_tick(AFTER_MIDNIGHT_ET)
    row = await get_row(db, 7)
    assert row.state == "live" and row.start_utc == moved
    assert upserts.await_count == 1  # deduplicated
