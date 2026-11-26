from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import discord
import httpx

from vezina.cogs import refresh as cog_mod


def make_bot(standings=True, games=True, feeds=True):
    cogs = {
        "Games": SimpleNamespace(schedule_tick=AsyncMock()) if games else None,
        "Feeds": SimpleNamespace(
            poll_all=AsyncMock(return_value=(3, 1)),
            backfill_text=AsyncMock(return_value="Backfilled 2d: 4 posts from 3 feeds."),
        )
        if feeds
        else None,
        "Stocks": SimpleNamespace(
            reprice=AsyncMock(return_value=SimpleNamespace(summary=lambda: "32 tickers redrawn"))
        ),
    }
    nhl = SimpleNamespace(standings=AsyncMock(return_value=[]))
    return SimpleNamespace(get_cog=lambda name: cogs.get(name), nhl=nhl), cogs


GUILD = cast(discord.Guild, SimpleNamespace(name="g"))


async def test_refresh_all_runs_every_part(monkeypatch):
    standings = AsyncMock(return_value=True)
    monkeypatch.setattr(cog_mod, "refresh_standings", standings)
    bot, cogs = make_bot()
    lines = await cog_mod.refresh_parts(bot, GUILD, "all")
    # one fetch for both parts; the forced reprice replaces the background one
    bot.nhl.standings.assert_awaited_once()
    rows = bot.nhl.standings.return_value
    standings.assert_awaited_once_with(bot, GUILD, force=True, rows=rows, notify=False)
    cast(Any, cogs["Stocks"]).reprice.assert_awaited_once_with(rows, force=True)
    cast(Any, cogs["Games"]).schedule_tick.assert_awaited_once()
    cast(Any, cogs["Feeds"]).poll_all.assert_awaited_once()
    assert lines == [
        "✅ Standings redrawn.",
        "✅ Tickers: 32 tickers redrawn.",
        "✅ Game schedule checked (channels opened/closed as due).",
        "✅ Feeds: 3 polled, 1 failed (see logs).",
    ]


async def test_refresh_one_part_only(monkeypatch):
    standings = AsyncMock(return_value=True)
    monkeypatch.setattr(cog_mod, "refresh_standings", standings)
    bot, cogs = make_bot()
    assert await cog_mod.refresh_parts(bot, GUILD, "standings") == ["✅ Standings redrawn."]
    cast(Any, cogs["Games"]).schedule_tick.assert_not_awaited()
    cast(Any, cogs["Stocks"]).reprice.assert_not_awaited()
    # standings alone: the stocks still follow them in the background
    assert standings.await_args is not None and standings.await_args.kwargs["notify"] is True


async def test_parts_not_needing_standings_do_not_fetch_them():
    bot, _ = make_bot()
    await cog_mod.refresh_parts(bot, GUILD, "games")
    bot.nhl.standings.assert_not_awaited()


async def test_a_failed_standings_fetch_fails_both_parts_once(monkeypatch):
    standings = AsyncMock(return_value=True)
    monkeypatch.setattr(cog_mod, "refresh_standings", standings)
    bot, cogs = make_bot()
    bot.nhl.standings.side_effect = httpx.HTTPError("down")
    lines = await cog_mod.refresh_parts(bot, GUILD, "all")
    assert lines[:2] == ["❌ Standings: HTTPError: down", "❌ Tickers: HTTPError: down"]
    bot.nhl.standings.assert_awaited_once()
    standings.assert_not_awaited()
    cast(Any, cogs["Stocks"]).reprice.assert_not_awaited()


async def test_a_failing_part_does_not_stop_the_others(monkeypatch):
    monkeypatch.setattr(cog_mod, "refresh_standings", AsyncMock(side_effect=RuntimeError("api")))
    bot, _ = make_bot(games=False)
    lines = await cog_mod.refresh_parts(bot, GUILD, "all")
    assert lines[0] == "❌ Standings: RuntimeError: api"
    assert lines[1].startswith("✅ Tickers")
    assert lines[2] == "⚠️ Games: not loaded."
    assert lines[3].startswith("✅ Feeds")


async def test_command_replies_ephemerally(monkeypatch):
    monkeypatch.setattr(cog_mod, "refresh_standings", AsyncMock(return_value=False))
    bot, _ = make_bot()
    cog = cog_mod.Refresh(cast(Any, bot))
    inter = SimpleNamespace(
        guild=GUILD,
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await cast(Any, cog.refresh.callback)(cog, inter, "standings")
    inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    text = inter.followup.send.await_args.args[0]
    assert "no #standings channel" in text
    assert inter.followup.send.await_args.kwargs["ephemeral"] is True


async def test_refresh_feeds_can_backfill():
    bot, cogs = make_bot()
    lines = await cog_mod.refresh_parts(bot, GUILD, "feeds", backfill_days=2)
    assert lines == ["✅ Feeds: Backfilled 2d: 4 posts from 3 feeds."]
    cast(Any, cogs["Feeds"]).backfill_text.assert_awaited_once_with(2, None)
    cast(Any, cogs["Feeds"]).poll_all.assert_not_awaited()
