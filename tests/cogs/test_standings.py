import dataclasses
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import httpx
import pytest

from tests.fakes import fake_interaction
from vezina.cogs import standings as cog_mod
from vezina.config import Config
from vezina.nhl.models import parse_standings


def fake_channel(channel_id=10, name="standings", existing=True, category=None):
    ch = MagicMock()
    ch.id = channel_id
    ch.name = name
    ch.category = category
    ch.send = AsyncMock(return_value=SimpleNamespace(id=99))
    partial_msg = MagicMock()
    if existing:
        partial_msg.edit = AsyncMock()
    else:
        resp = SimpleNamespace(status=404, reason="Not Found")
        partial_msg.edit = AsyncMock(
            side_effect=discord.NotFound(cast(Any, resp), "Unknown Message")
        )
    ch.get_partial_message = MagicMock(return_value=partial_msg)
    return ch


@pytest.fixture
def make_bot(db, nhl_fixture):
    def make(channels):
        rows = parse_standings(nhl_fixture("standings"))
        guild = SimpleNamespace(name="g", text_channels=channels, emojis=[])
        bot = SimpleNamespace(
            config=Config(),
            db=db,
            nhl=SimpleNamespace(standings=AsyncMock(return_value=rows)),
            guilds=[guild],
        )
        return bot, guild

    return make


async def test_refresh_posts_when_no_kv(make_bot, db):
    ch = fake_channel()
    bot, guild = make_bot([ch])
    assert await cog_mod.refresh_standings(bot, guild)
    ch.send.assert_awaited_once()
    embeds = ch.send.await_args.kwargs["embeds"]
    files = ch.send.await_args.kwargs["files"]
    names = ["atlantic", "metropolitan", "central", "pacific"]
    assert [f.filename for f in files] == [f"standings-{n}.png" for n in names]
    assert [e.image.url for e in embeds] == [f"attachment://standings-{n}.png" for n in names]
    assert embeds[-1].timestamp is not None and embeds[0].timestamp is None
    assert await db.kv_get(cog_mod.KV_KEY) == "10:99"


async def test_malformed_kv_value_reposts_instead_of_raising(make_bot, db, monkeypatch):
    fake_render(monkeypatch)
    ch = fake_channel()
    bot, guild = make_bot([ch])
    for bad in ("garbage", "10:", "10:55:1"):
        await db.kv_set(cog_mod.KV_KEY, bad)
        assert await cog_mod.refresh_standings(bot, guild, force=True) == "drawn"
        assert await db.kv_get(cog_mod.KV_KEY) == "10:99"  # replaced by the new post
    assert ch.send.await_count == 3


def fake_render(monkeypatch):
    drawn = []

    def render(rows, logos):
        drawn.append(len(rows))
        return [("Atlantic", f"png{len(drawn)}".encode())]

    monkeypatch.setattr(cog_mod.standings_image, "render", render)
    return drawn


async def test_unchanged_standings_are_not_redrawn(make_bot, db, monkeypatch):
    drawn = fake_render(monkeypatch)
    ch = fake_channel()
    bot, guild = make_bot([ch])
    await db.kv_set(cog_mod.KV_KEY, "10:55")
    assert await cog_mod.refresh_standings(bot, guild) == "drawn"
    assert await cog_mod.refresh_standings(bot, guild) == "unchanged"
    assert drawn == [32]
    ch.get_partial_message.return_value.edit.assert_awaited_once()
    ch.send.assert_not_awaited()


async def test_changed_standings_redraw_and_swap_the_image(make_bot, db, monkeypatch):
    drawn = fake_render(monkeypatch)
    ch = fake_channel()
    bot, guild = make_bot([ch])
    await db.kv_set(cog_mod.KV_KEY, "10:55")
    await cog_mod.refresh_standings(bot, guild)
    rows = bot.nhl.standings.return_value
    bot.nhl.standings.return_value = [dataclasses.replace(rows[0], points=99), *rows[1:]]
    assert await cog_mod.refresh_standings(bot, guild) == "drawn"
    assert drawn == [32, 32]
    edits = ch.get_partial_message.return_value.edit.await_args_list
    assert [e.kwargs["attachments"][0].fp.read() for e in edits] == [b"png1", b"png2"]


async def test_stale_or_forced_standings_are_redrawn(make_bot, db, monkeypatch):
    drawn = fake_render(monkeypatch)
    bot, guild = make_bot([fake_channel()])
    await db.kv_set(cog_mod.KV_KEY, "10:55")
    await cog_mod.refresh_standings(bot, guild)
    assert await cog_mod.refresh_standings(bot, guild, force=True) == "drawn"
    state = json.loads(await db.kv_get(cog_mod.STATE_KEY))
    old = datetime.fromisoformat(state["at"]) - cog_mod.REDRAW_AFTER
    await db.kv_set(cog_mod.STATE_KEY, json.dumps({**state, "at": old.isoformat()}))
    assert await cog_mod.refresh_standings(bot, guild) == "drawn"
    assert drawn == [32, 32, 32]


async def test_verify_reposts_a_deleted_unchanged_message(make_bot, db, monkeypatch):
    drawn = fake_render(monkeypatch)
    ch = fake_channel()
    bot, guild = make_bot([ch])
    await db.kv_set(cog_mod.KV_KEY, "10:55")
    await cog_mod.refresh_standings(bot, guild)
    ch.fetch_message = AsyncMock()  # still there: nothing to do
    assert await cog_mod.refresh_standings(bot, guild, verify=True) == "unchanged"
    ch.fetch_message.assert_awaited_once_with(55)
    resp = SimpleNamespace(status=404, reason="Not Found")
    ch.fetch_message = AsyncMock(side_effect=discord.NotFound(cast(Any, resp), "gone"))
    ch.get_partial_message.return_value.edit.side_effect = discord.NotFound(cast(Any, resp), "gone")
    assert await cog_mod.refresh_standings(bot, guild, verify=True) == "drawn"
    ch.send.assert_awaited_once()
    assert await db.kv_get(cog_mod.KV_KEY) == "10:99"
    assert drawn == [32, 32]


async def test_text_fallback_retries_the_images_next_time(make_bot, db, monkeypatch):
    def broken(rows, logos):
        raise RuntimeError("no fonts")

    monkeypatch.setattr(cog_mod.standings_image, "render", broken)
    bot, guild = make_bot([fake_channel()])
    await db.kv_set(cog_mod.KV_KEY, "10:55")
    assert await cog_mod.refresh_standings(bot, guild) == "drawn"
    assert await cog_mod.refresh_standings(bot, guild) == "drawn"
    assert await db.kv_get(cog_mod.STATE_KEY) is None


async def test_text_embeds_when_drawing_fails(make_bot, monkeypatch):
    def boom(rows, logos):
        raise OSError("no font")

    monkeypatch.setattr(cog_mod.standings_image, "render", boom)
    ch = fake_channel()
    bot, guild = make_bot([ch])
    assert await cog_mod.refresh_standings(bot, guild)
    assert len(ch.send.await_args.kwargs["embeds"]) == 4  # one per division
    assert "files" not in ch.send.await_args.kwargs


async def test_no_standings_still_posts_a_message(make_bot):
    ch = fake_channel()
    bot, guild = make_bot([ch])
    bot.nhl.standings.return_value = []
    assert await cog_mod.refresh_standings(bot, guild)
    (embed,) = ch.send.await_args.kwargs["embeds"]
    assert embed.description == "No standings yet."


async def test_refresh_edits_when_kv_present(make_bot, db):
    ch = fake_channel()
    bot, guild = make_bot([ch])
    await db.kv_set(cog_mod.KV_KEY, "10:55")
    assert await cog_mod.refresh_standings(bot, guild)
    ch.get_partial_message.assert_called_once_with(55)
    ch.get_partial_message.return_value.edit.assert_awaited_once()
    ch.send.assert_not_awaited()


async def test_refresh_reposts_when_message_gone(make_bot, db):
    ch = fake_channel(existing=False)
    bot, guild = make_bot([ch])
    await db.kv_set(cog_mod.KV_KEY, "10:55")
    await cog_mod.refresh_standings(bot, guild)
    ch.send.assert_awaited_once()
    assert await db.kv_get(cog_mod.KV_KEY) == "10:99"


async def test_refresh_reposts_when_channel_changed(make_bot, db):
    ch = fake_channel(channel_id=11)
    bot, guild = make_bot([ch])
    await db.kv_set(cog_mod.KV_KEY, "10:55")
    await cog_mod.refresh_standings(bot, guild)
    ch.get_partial_message.assert_not_called()
    assert await db.kv_get(cog_mod.KV_KEY) == "11:99"


async def test_refresh_without_channel_still_notifies(make_bot):
    bot, guild = make_bot([fake_channel(name="general")])
    bot.dispatch = MagicMock()
    assert await cog_mod.refresh_standings(bot, guild) is None
    # the stock prices keep following the standings without a #standings channel
    bot.dispatch.assert_called_once_with("standings_updated", bot.nhl.standings.return_value)
    bot.dispatch.reset_mock()
    assert await cog_mod.refresh_standings(bot, guild, notify=False) is None
    bot.dispatch.assert_not_called()
    bot.nhl.standings.assert_awaited_once()  # nothing to do without notify: no fetch


async def test_given_rows_are_used_and_notify_can_be_skipped(make_bot, monkeypatch):
    drawn = fake_render(monkeypatch)
    bot, guild = make_bot([fake_channel()])
    bot.dispatch = MagicMock()
    rows = bot.nhl.standings.return_value[:16]
    assert await cog_mod.refresh_standings(bot, guild, rows=rows, notify=False) == "drawn"
    bot.nhl.standings.assert_not_awaited()
    bot.dispatch.assert_not_called()
    assert drawn == [16]
    await cog_mod.refresh_standings(bot, guild, rows=rows)
    bot.dispatch.assert_called_once_with("standings_updated", rows)


async def test_unchanged_standings_are_posted_to_a_recreated_channel(make_bot, db, monkeypatch):
    drawn = fake_render(monkeypatch)
    old = fake_channel()
    bot, guild = make_bot([old])
    await db.kv_set(cog_mod.KV_KEY, "10:55")
    await cog_mod.refresh_standings(bot, guild)
    new = fake_channel(channel_id=11)  # #standings recreated outside /setup
    guild.text_channels = [new]
    assert await cog_mod.refresh_standings(bot, guild) == "drawn"
    new.send.assert_awaited_once()
    assert await db.kv_get(cog_mod.KV_KEY) == "11:99"
    assert drawn == [32, 32]


async def test_an_archived_namesake_is_not_used(make_bot, db, monkeypatch):
    """After /archive #standings and /setup, the images go to the live one."""
    fake_render(monkeypatch)
    archived = fake_channel(channel_id=9, category=SimpleNamespace(name="Archive"))
    live = fake_channel(channel_id=11)
    bot, guild = make_bot([archived, live])
    assert await cog_mod.refresh_standings(bot, guild) == "drawn"
    archived.send.assert_not_awaited()
    live.send.assert_awaited_once()
    assert await db.kv_get(cog_mod.KV_KEY) == "11:99"


async def test_concurrent_refreshes_post_one_message(make_bot, db, monkeypatch):
    import asyncio

    fake_render(monkeypatch)
    ch = fake_channel()
    bot, guild = make_bot([ch])
    await asyncio.gather(*(cog_mod.refresh_standings(bot, guild) for _ in range(3)))
    ch.send.assert_awaited_once()  # the others edit (or skip) the message it posted
    assert await db.kv_get(cog_mod.KV_KEY) == "10:99"


def test_footer_dates_the_drawing():
    when = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    *_, last = cog_mod.image_embeds([("Atlantic", b""), ("Central", b"")], when)
    assert last.footer.text == "Standings as of" and last.timestamp == when


async def test_loop_survives_httpx_error(make_bot):
    bot, guild = make_bot([fake_channel()])
    bot.guilds = [guild]
    cog = cog_mod.Standings(bot)
    failing = AsyncMock(side_effect=[httpx.HTTPError("down"), True])
    with patch.object(cog_mod, "refresh_standings", failing):
        await cog.refresh_loop.coro(cog)  # logged, loop keeps running
        await cog.refresh_loop.coro(cog)
    assert failing.await_count == 2


async def test_refresh_command(make_bot):
    bot, guild = make_bot([fake_channel()])
    cog = cog_mod.Standings(bot)
    interaction = fake_interaction(guild=guild)
    await cast(Any, cog.refresh.callback)(cog, interaction)
    assert "refreshed" in interaction.followup.send.await_args.args[0]


async def test_setup_step_registered_and_handles_errors(make_bot):
    assert (30, cog_mod.standings_step) in cog_mod.Standings.setup_steps
    bot, guild = make_bot([fake_channel()])
    bot.nhl.standings.side_effect = httpx.HTTPError("down")
    result = await cog_mod.standings_step(bot, guild)
    assert result is not None and "skipped" in result
