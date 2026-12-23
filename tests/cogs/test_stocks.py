import dataclasses
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from tests.fakes import fake_interaction
from vezina import names
from vezina.cogs import stocks as cog_mod
from vezina.games import store as games
from vezina.nhl.models import GameClock, PlayByPlay, ScheduledGame, parse_standings
from vezina.onboarding import store as profiles
from vezina.services.refs import message_in
from vezina.stocks import market
from vezina.stocks import store as stocks


def ticker_channel():
    ch = MagicMock()
    ch.id = 77
    ch.name = names.TICKERS
    ch.send = AsyncMock(side_effect=lambda **kw: SimpleNamespace(id=1000 + ch.send.await_count))
    ch.get_partial_message = MagicMock(return_value=SimpleNamespace(edit=AsyncMock()))
    return ch


NOW = datetime(2026, 11, 24, 12, tzinfo=UTC)


class FrozenDatetime(datetime):
    """The cog's clock, held at NOW: a test reading "today" itself would
    otherwise disagree with the cog's across midnight UTC."""

    @classmethod
    def now(cls, tz=None):  # pyright: ignore[reportIncompatibleMethodOverride]
        return NOW if tz is None else NOW.astimezone(tz)


@pytest.fixture
def frozen(monkeypatch):
    monkeypatch.setattr(cog_mod, "datetime", FrozenDatetime)


@pytest.fixture
def env(db, nhl_fixture):
    rows = parse_standings(nhl_fixture("standings"))
    feed = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    channel = ticker_channel()
    guild = SimpleNamespace(id=1, text_channels=[channel], emojis=[])
    nhl = SimpleNamespace(
        standings=AsyncMock(return_value=rows), play_by_play=AsyncMock(return_value=feed)
    )
    bot = SimpleNamespace(db=db, nhl=nhl, config=SimpleNamespace(bot=SimpleNamespace(guild_id=1)))
    bot.get_guild = lambda _id: guild
    cog = cog_mod.Stocks(cast(Any, bot))
    return SimpleNamespace(cog=cog, bot=bot, db=db, rows=rows, feed=feed, channel=channel)


def interaction(user_id=5):
    return fake_interaction(user=SimpleNamespace(id=user_id))


async def onboard(db, user_id=5):
    await profiles.claim_minor(db, user_id, False)
    await profiles.complete_onboarding(db, user_id)


async def reply(env, coro_fn, *args):
    inter = interaction()
    await cast(Any, coro_fn.callback)(env.cog, inter, *args)
    call = inter.followup.send.await_args
    assert call.kwargs.get("ephemeral") is True
    return call.args[0] if call.args else call.kwargs["embed"]


async def test_only_changed_or_stale_tickers_are_redrawn(env):
    await env.db.kv_set(cog_mod.BACKFILLED, "2026-11-24")  # history already loaded
    t0 = datetime(2026, 11, 24, tzinfo=UTC)
    result = await env.cog.reprice(env.rows, t0)
    assert len(result.changed) == 32 and env.channel.send.await_count == 32
    assert result.drawn == 32
    assert await env.db.kv_get(cog_mod.ticker_key("CHI")) is not None
    edit = env.channel.get_partial_message.return_value.edit
    # no price change: nothing is redrawn
    assert (await env.cog.reprice(env.rows, t0 + timedelta(minutes=10))).drawn == 0
    # CHI wins a game: only its chart is redrawn, in place
    bumped = [
        dataclasses.replace(r, points=r.points + 2) if r.abbrev == "CHI" else r for r in env.rows
    ]
    result = await env.cog.reprice(bumped, t0 + timedelta(minutes=20))
    assert result.changed == ["CHI"] and result.drawn == 1
    assert env.channel.send.await_count == 32  # edited in place, no new posts
    assert [c.kwargs["attachments"][0].filename for c in edit.await_args_list] == ["ticker-chi.png"]
    # drawings older than REDRAW_AFTER are redrawn anyway; CHI's is newer
    later = t0 + cog_mod.REDRAW_AFTER + timedelta(minutes=10)
    assert (await env.cog.reprice(bumped, later)).drawn == 31
    # /refresh forces every one
    assert (await env.cog.reprice(bumped, later, force=True)).drawn == 32


async def test_verify_reposts_deleted_tickers(env):
    await env.db.kv_set(cog_mod.BACKFILLED, "2026-11-24")
    t0 = datetime(2026, 11, 24, tzinfo=UTC)
    await env.cog.reprice(env.rows, t0)
    chi = message_in(await env.db.kv_get(cog_mod.ticker_key("CHI")), 77)
    ids = [message_in(await env.db.kv_get(cog_mod.ticker_key(t.abbrev)), 77) for t in cog_mod.TEAMS]
    seen = {}

    def history(limit, after):
        seen["after"] = after.id

        async def gen():
            for i in ids:
                if i != chi:
                    yield SimpleNamespace(id=i)

        return gen()

    env.channel.history = history
    result = await env.cog.reprice(env.rows, t0 + timedelta(minutes=10), verify=True)
    assert result.drawn == 1 and env.channel.send.await_count == 33
    assert seen["after"] == min(i for i in ids if i) - 1
    assert await env.db.kv_get(cog_mod.ticker_key("CHI")) == "77:1033"


async def test_malformed_ticker_ref_is_reposted_not_an_error(env):
    """A garbled kv value counts as no message (a new ticker is posted and
    stored) instead of raising ValueError on every repricing."""
    await env.db.kv_set(cog_mod.BACKFILLED, "2026-11-24")
    await env.db.kv_set(cog_mod.ticker_key("CHI"), "garbage")
    t0 = datetime(2026, 11, 24, tzinfo=UTC)
    assert (await env.cog.reprice(env.rows, t0)).drawn == 32
    assert message_in(await env.db.kv_get(cog_mod.ticker_key("CHI")), 77) is not None


async def test_standings_refresh_dispatches_the_reprice(env):
    from vezina.cogs.standings import refresh_standings

    dispatched = []
    env.bot.dispatch = lambda name, *args: dispatched.append((name, args))
    standings = MagicMock()
    standings.name = names.STANDINGS
    standings.send = AsyncMock(return_value=SimpleNamespace(id=1))
    guild = SimpleNamespace(name="g", text_channels=[standings], emojis=[])
    await refresh_standings(env.bot, cast(Any, guild))
    assert dispatched == [("standings_updated", (env.rows,))]


async def test_trading_needs_onboarding(env):
    text = await reply(env, env.cog.buy, "CHI", 1)
    assert "onboarding" in text


async def test_buy_and_sell_through_the_commands(env):
    await onboard(env.db)
    price = (await env.cog.current_prices())["CHI"]
    text = await reply(env, env.cog.buy, "chi", 2)
    assert text.startswith(f"Bought 2 CHI at {price} = {2 * price} points.")
    text = await reply(env, env.cog.sell, "Blackhawks", None)
    assert text.startswith(f"Sold 2 CHI at {price}")
    assert "Unknown team" in await reply(env, env.cog.buy, "Nowhere", 1)


async def live_game(env, *, intermission, away="CHI", home="MIN"):
    now = datetime.now(UTC)
    await games.upsert(env.db, ScheduledGame(9, away, home, now - timedelta(minutes=40), "LIVE"))
    clock = GameClock(2, "REG", "10:00", not intermission, intermission)
    env.bot.nhl.play_by_play.return_value = dataclasses.replace(env.feed, state="LIVE", clock=clock)


async def test_no_trading_while_the_puck_is_in_play(env):
    await onboard(env.db)
    await live_game(env, intermission=False)
    text = await reply(env, env.cog.buy, "CHI", 1)
    assert "isn't trading right now" in text and "game is on" in text
    assert "Bought" in await reply(env, env.cog.buy, "TOR", 1)  # other teams still trade


async def test_leaderboard_error_is_private(env):
    env.bot.nhl.standings = AsyncMock(side_effect=httpx.HTTPError("down"))
    inter = interaction()
    inter.delete_original_response = AsyncMock()
    await cast(Any, env.cog.leaderboard.callback)(env.cog, inter)
    inter.delete_original_response.assert_awaited_once()  # the public "thinking" message
    call = inter.followup.send.await_args
    assert "Couldn't reach the NHL" in call.args[0] and call.kwargs["ephemeral"] is True


async def test_no_trading_in_intermission_either(env):
    await onboard(env.db)
    await live_game(env, intermission=True)  # the score so far is known
    assert "game is on" in await reply(env, env.cog.buy, "MIN", 1)


async def test_a_floor_team_game_closes_every_team(env):
    """VAN has the fixture's fewest points (price 1): its result shifts every
    price, so no team trades until the standings count it."""
    await onboard(env.db)
    assert market.floor_teams(await env.cog.current_prices()) == {"VAN"}
    await live_game(env, intermission=False, away="VAN", home="SEA")
    text = await reply(env, env.cog.buy, "TOR", 1)
    assert "isn't trading right now" in text and "VAN (lowest-priced" in text
    assert "game is on" in await reply(env, env.cog.sell, "SEA", None)


async def test_portfolio_and_leaderboard(env):
    await onboard(env.db)
    await reply(env, env.cog.buy, "CHI", 1)
    embed = await reply(env, env.cog.portfolio)
    assert {f.name for f in embed.fields} == {"Cash", "Net worth", "Shares"}
    inter = interaction()
    await cast(Any, env.cog.leaderboard.callback)(env.cog, inter)
    board = inter.followup.send.await_args.kwargs["embed"]
    assert board.description.startswith("1. <@5> · **100**")


async def test_departed_members_stock_data_is_purged(db):
    from vezina import privacy

    await onboard(db, 9)
    await stocks.buy(db, 9, "CHI", 1, {"CHI": 5})
    await db.execute("UPDATE user_profile SET left_at = ?", ("2026-01-01T00:00:00+00:00",))
    assert await privacy.purge_departed(db, datetime(2026, 6, 1, tzinfo=UTC)) == 1
    for table in ("stock_accounts", "stock_holdings", "stock_trades"):
        assert await db.fetchall(f"SELECT * FROM {table}") == []


def test_setup_step_and_layout():
    from vezina.config import Config
    from vezina.layout.spec import build_spec

    assert (40, cog_mod.tickers_step) in cog_mod.Stocks.setup_steps
    stocks_category = build_spec(Config()).category(names.STOCKS)
    assert [c.name for c in stocks_category.channels] == [names.STOCKS_CHAT, names.TICKERS]


async def test_backfill_loads_two_weeks_once(env):
    from datetime import date

    asked = []

    async def standings(day=None):
        asked.append(day)
        if day is None:
            return env.rows
        # MIN (top of the league) gains a point a day; the lowest team stays put
        n = (date(2026, 11, 24) - day).days
        return [
            dataclasses.replace(r, points=r.points - n) if r.abbrev == "MIN" else r
            for r in env.rows
        ]

    env.bot.nhl.standings = standings
    added = await env.cog.backfill_once(date(2026, 11, 24))
    assert asked == [date(2026, 11, 24) - timedelta(days=d) for d in range(14, 0, -1)]
    history = await stocks.history(env.db, "MIN")
    assert len(history) == 14 and history[0][0].date() == date(2026, 11, 10)
    assert added == 14 + 31  # every MIN day, one point for each other team
    assert await env.cog.backfill_once(date(2026, 11, 24)) == 0  # only once


async def test_setup_step_backfills_and_draws_every_ticker(env, frozen):
    async def standings(day=None):
        return env.rows

    env.bot.nhl.standings = standings
    env.bot.get_cog = lambda name: env.cog
    text = await cog_mod.tickers_step(env.bot, cast(Any, env.bot.get_guild(1)))
    assert text is not None and "32 tickers redrawn" in text
    assert await env.db.kv_get(cog_mod.BACKFILLED) == NOW.date().isoformat()


async def test_ticker_command_is_private_and_defaults_to_the_channels_team(env):
    from vezina.nhl.teams import BY_ABBREV

    await env.cog.reprice(env.rows, datetime(2026, 11, 24, tzinfo=UTC))
    inter = interaction()
    await cast(Any, env.cog.ticker.callback)(env.cog, inter, "Blackhawks")
    call = inter.followup.send.await_args
    assert call.kwargs["ephemeral"] is True
    assert call.kwargs["file"].filename == "ticker-chi.png"

    in_team_channel = interaction()
    category = SimpleNamespace(name=names.team_category(BY_ABBREV["TOR"]))
    in_team_channel.channel = SimpleNamespace(category=category)
    await cast(Any, env.cog.ticker.callback)(env.cog, in_team_channel, None)
    assert in_team_channel.followup.send.await_args.kwargs["file"].filename == "ticker-tor.png"

    elsewhere = interaction()
    elsewhere.channel = SimpleNamespace(category=None)
    await cast(Any, env.cog.ticker.callback)(env.cog, elsewhere, None)
    assert "Which team?" in elsewhere.followup.send.await_args.args[0]


async def test_first_reprice_loads_the_past_prices_by_itself(env, frozen):
    """No /setup needed: the first standings refresh backfills the history."""

    async def standings(day=None):
        if day is None:
            return env.rows
        n = (NOW.date() - day).days  # MIN a point lower per day back
        return [
            dataclasses.replace(r, points=r.points - n) if r.abbrev == "MIN" else r
            for r in env.rows
        ]

    env.bot.nhl.standings = standings
    result = await env.cog.reprice(env.rows)
    assert result.backfilled > 0
    history = await stocks.history(env.db, "MIN")
    assert len(history) == 15  # 14 past days + today
    assert history[0][0].date() == NOW.date() - timedelta(days=14)
    assert (await env.cog.reprice(env.rows)).backfilled == 0  # once only


async def test_backfill_failure_does_not_block_repricing(env):
    import httpx

    async def standings(day=None):
        if day is not None:
            raise httpx.HTTPError("down")
        return env.rows

    env.bot.nhl.standings = standings
    result = await env.cog.reprice(env.rows)
    assert result.backfilled == 0 and len(result.changed) == 32
    assert await env.db.kv_get(cog_mod.BACKFILLED) is None  # retried next time


T0 = datetime(2026, 11, 24, tzinfo=UTC)
START = T0 + timedelta(hours=1)


def played(rows, *teams):
    """The standings once `teams` each played one more game (and won it)."""
    return [
        dataclasses.replace(r, games_played=r.games_played + 1, points=r.points + 2)
        if r.abbrev in teams
        else r
        for r in rows
    ]


async def chi_min_game(env):
    await env.db.kv_set(cog_mod.BACKFILLED, "2026-11-24")
    await games.upsert(env.db, ScheduledGame(9, "CHI", "MIN", START, "FUT"))


async def test_after_a_final_trading_waits_until_the_standings_count_it(env):
    await chi_min_game(env)
    await env.cog.reprice(env.rows, T0)  # before puck drop
    await env.cog.reprice(env.rows, START + timedelta(minutes=5))  # in progress
    final_at = START + timedelta(hours=2, minutes=30)
    await games.update(env.db, 9, state="final", final_at=final_at)
    after = final_at + timedelta(minutes=10)
    # prices followed the standings after the final, but they don't count it yet
    await env.cog.reprice(env.rows, after)
    assert "standings count it" in (await env.cog.closed("CHI", after) or "")
    assert await env.cog.closed("TOR", after) is None  # other teams trade
    # 30 min after the final the game is archived: still closed
    await games.mark_archived(env.db, 9)
    later = final_at + timedelta(minutes=40)
    await env.cog.reprice(env.rows, later)
    assert "standings count it" in (await env.cog.closed("MIN", later) or "")
    # the standings count it: open
    await env.cog.reprice(played(env.rows, "CHI", "MIN"), later + timedelta(minutes=10))
    assert await env.cog.closed("CHI", later + timedelta(minutes=10)) is None
    assert await env.cog.closed("MIN", later + timedelta(minutes=10)) is None
    env.bot.nhl.play_by_play.assert_not_awaited()  # the bot saw the final: no feed needed


async def test_after_a_floor_team_final_every_team_waits_for_its_count(env):
    await env.db.kv_set(cog_mod.BACKFILLED, "2026-11-24")
    await games.upsert(env.db, ScheduledGame(9, "VAN", "SEA", START, "FUT"))
    await env.cog.reprice(env.rows, T0)
    await env.cog.reprice(env.rows, START + timedelta(minutes=5))
    final_at = START + timedelta(hours=2, minutes=30)
    await games.update(env.db, 9, state="final", final_at=final_at)
    after = final_at + timedelta(minutes=10)
    await env.cog.reprice(env.rows, after)
    assert "VAN (lowest-priced" in (await env.cog.closed("TOR", after) or "")
    await env.cog.reprice(played(env.rows, "VAN", "SEA"), after + timedelta(minutes=5))
    assert await env.cog.closed("TOR", after + timedelta(minutes=5)) is None


async def test_a_game_that_ended_while_the_bot_was_offline_stays_closed(env):
    await chi_min_game(env)
    await env.cog.reprice(env.rows, T0)  # last standings before going offline
    # back after the game: it was archived at once, without a final_at
    back = START + timedelta(hours=4)
    await games.update(env.db, 9, state="archived")
    assert "standings count it" in (await env.cog.closed("CHI", back) or "")
    await env.cog.reprice(env.rows, back)  # the standings lag the final
    assert "standings count it" in (await env.cog.closed("CHI", back) or "")
    await env.cog.reprice(played(env.rows, "CHI", "MIN"), back + timedelta(minutes=10))
    assert await env.cog.closed("CHI", back + timedelta(minutes=10)) is None


async def test_back_online_with_the_result_counted_already_trades(env):
    await chi_min_game(env)
    await env.cog.reprice(env.rows, T0)
    back = START + timedelta(hours=4)
    await games.update(env.db, 9, state="archived")
    await env.cog.reprice(played(env.rows, "CHI", "MIN"), back)  # first look counts it
    assert await env.cog.closed("CHI", back) is None


async def test_an_archived_unplayed_game_does_not_close_trading(env):
    await chi_min_game(env)
    await env.cog.reprice(env.rows, T0)
    await env.cog.reprice(env.rows, START + timedelta(minutes=5))
    await games.update(env.db, 9, state="archived")  # postponed
    env.bot.nhl.play_by_play.return_value = dataclasses.replace(env.feed, state="PPD")
    assert await env.cog.closed("CHI", START + timedelta(hours=1)) is None


async def test_old_games_are_forgotten(env):
    await chi_min_game(env)
    await env.cog.reprice(env.rows, START + timedelta(minutes=5))
    assert "9" in cog_mod._json(await env.db.kv_get(cog_mod.PREGAME_GP))
    await games.update(env.db, 9, state="archived", final_at=START + timedelta(hours=3))
    await env.cog.reprice(env.rows, START + cog_mod.ENDED_WINDOW + timedelta(minutes=1))
    assert cog_mod._json(await env.db.kv_get(cog_mod.PREGAME_GP)) == {}


async def test_trading_reopens_only_once_the_new_price_is_recorded(env):
    import asyncio

    await chi_min_game(env)
    await env.cog.reprice(env.rows, START + timedelta(minutes=5))  # in progress
    final_at = START + timedelta(hours=2, minutes=30)
    await games.update(env.db, 9, state="final", final_at=final_at)
    after = final_at + timedelta(minutes=10)
    old_price = (await stocks.latest_prices(env.db))["CHI"]
    async with env.cog.lock:  # e.g. /setup redrawing the tickers
        task = asyncio.create_task(env.cog.reprice(played(env.rows, "CHI", "MIN"), after))
        async with asyncio.timeout(2):
            while not env.cog.lock._waiters:  # the repricing waits for the lock
                await asyncio.sleep(0.01)
        # the standings count the win but the price doesn't yet: no trading on it
        assert (await stocks.latest_prices(env.db))["CHI"] == old_price
        assert "standings count it" in (await env.cog.closed("CHI", after) or "")
    await task
    assert (await stocks.latest_prices(env.db))["CHI"] == old_price + 2
    assert await env.cog.closed("CHI", after) is None


async def test_concurrent_reprices_backfill_once(env):
    import asyncio

    asked = []

    async def standings(day=None):
        asked.append(day)
        await asyncio.sleep(0)
        return env.rows

    env.bot.nhl.standings = standings
    await asyncio.gather(env.cog.reprice(env.rows), env.cog.reprice(env.rows, force=True))
    assert len([d for d in asked if d is not None]) == cog_mod.BACKFILL_DAYS


def status_error(code):
    import httpx

    request = httpx.Request("GET", "https://example.invalid/standings")
    return httpx.HTTPStatusError("x", request=request, response=httpx.Response(code))


async def test_backfill_skips_a_day_the_api_refuses(env):
    from datetime import date

    today = date(2026, 11, 24)
    missing = today - timedelta(days=3)

    async def standings(day=None):
        if day == missing:
            raise status_error(404)
        return env.rows

    env.bot.nhl.standings = standings
    assert await env.cog.backfill_once(today) == 32  # one point per team, the oldest day
    assert await env.db.kv_get(cog_mod.BACKFILLED) == today.isoformat()


async def test_backfill_retries_after_a_server_error(env):
    import httpx

    async def standings(day=None):
        raise status_error(503)

    env.bot.nhl.standings = standings
    with pytest.raises(httpx.HTTPStatusError):
        await env.cog.backfill_once()
    assert await env.db.kv_get(cog_mod.BACKFILLED) is None


async def test_setup_step_only_verifies_once_prices_exist(env):
    await env.db.kv_set(cog_mod.BACKFILLED, "2026-11-24")
    await env.cog.reprice(env.rows)  # the standings step's repricing
    env.bot.nhl.standings = AsyncMock(side_effect=AssertionError("no refetch"))
    env.bot.get_cog = lambda name: env.cog

    async def history(limit, after):
        for i in range(1001, 1033):
            yield SimpleNamespace(id=i)

    env.channel.history = history
    text = await cog_mod.tickers_step(env.bot, cast(Any, env.bot.get_guild(1)))
    assert text == "Stock tickers: 0 tickers redrawn."
    assert env.channel.send.await_count == 32


async def test_leaderboard_leaves_out_departed_members(env):
    await onboard(env.db, 5)
    await onboard(env.db, 6)
    price = await env.cog.current_prices()
    await stocks.account(env.db, 5, price)
    await stocks.account(env.db, 6, price)
    await env.db.execute("UPDATE user_profile SET left_at = ? WHERE user_id = 6", ("2026-11-01",))
    assert [u for u, _ in await stocks.leaderboard(env.db, price)] == [5]
