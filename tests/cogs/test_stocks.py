import dataclasses
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import httpx
import pytest

from tests.betting import onboard
from tests.fakes import fake_interaction, frozen_datetime
from vezina import names
from vezina.cogs import stocks as cog_mod
from vezina.games import store as games
from vezina.nhl.models import GameClock, PlayByPlay, ScheduledGame, parse_standings
from vezina.parlays import store as bets
from vezina.parlays.rules import LOST, MONEYLINE, WON, Leg, Selection, Slip
from vezina.services.refs import message_in
from vezina.stocks import market
from vezina.stocks import store as stocks


def ticker_channel(cid=77, category=None):
    ch = MagicMock()
    ch.id = cid
    ch.name = names.TICKERS
    ch.category = category
    ch.send = AsyncMock(side_effect=lambda **kw: SimpleNamespace(id=1000 + ch.send.await_count))
    ch.get_partial_message = MagicMock(return_value=SimpleNamespace(edit=AsyncMock()))
    return ch


NOW = datetime(2026, 11, 24, 12, tzinfo=UTC)


@pytest.fixture
def frozen(monkeypatch):
    monkeypatch.setattr(cog_mod, "datetime", frozen_datetime(NOW))


@pytest.fixture
def env(db, nhl_fixture, monkeypatch):
    # tests/stocks/test_chart.py checks the drawing: here only which charts are
    # drawn matters, and a real one takes ~30 ms (a reprice draws all 32)
    monkeypatch.setattr(cog_mod.chart, "render", lambda abbrev, *args: abbrev.encode())
    rows = parse_standings(nhl_fixture("standings"))
    feed = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    channel = ticker_channel()
    guild = SimpleNamespace(id=1, text_channels=[channel], emojis=[])
    nhl = SimpleNamespace(
        standings=AsyncMock(return_value=rows), play_by_play=AsyncMock(return_value=feed)
    )
    config = SimpleNamespace(
        bot=SimpleNamespace(guild_id=1), parlays=SimpleNamespace(enabled=False)
    )
    bot = SimpleNamespace(db=db, nhl=nhl, config=config)
    bot.get_guild = lambda _id: guild
    cog = cog_mod.Stocks(cast(Any, bot))
    return SimpleNamespace(cog=cog, bot=bot, db=db, rows=rows, feed=feed, channel=channel)


def interaction(user_id=5):
    return fake_interaction(user=SimpleNamespace(id=user_id))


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
    # drawings older than REDRAW_AFTER are redrawn anyway (CHI's is newer), but only
    # STALE_REDRAWS per repricing: 31 attachment edits back to back draw Discord 429s
    later = t0 + cog_mod.REDRAW_AFTER + timedelta(minutes=10)
    stale = cog_mod.STALE_REDRAWS
    assert 0 < stale < 15
    assert (await env.cog.reprice(bumped, later)).drawn == stale
    # a ticker whose price moved (VGK, last in TEAMS: still stale) is drawn on top
    # of the stale ones, not held back by the cap
    bumped = [
        dataclasses.replace(r, points=r.points + 2) if r.abbrev == "VGK" else r for r in bumped
    ]
    at = later + timedelta(minutes=10)
    assert (await env.cog.reprice(bumped, at)).drawn == stale + 1
    # the rest follow over the next repricings, so their next expiry is spread out
    passes = []
    while True:
        at += timedelta(minutes=10)
        drawn = (await env.cog.reprice(bumped, at)).drawn
        if not drawn:
            break
        passes.append(drawn)
    assert set(passes[:-1]) == {stale} and 0 < passes[-1] <= stale
    assert stale + (stale + 1) + sum(passes) == 32  # each ticker redrawn once
    # /refresh forces every one
    assert (await env.cog.reprice(bumped, later, force=True)).drawn == 32


async def test_an_archived_tickers_namesake_is_not_used(env):
    """After archiving #tickers and /setup, the charts go to the live one."""
    archived = ticker_channel(76, SimpleNamespace(name=names.ARCHIVE))
    env.bot.get_guild(1).text_channels.insert(0, archived)
    await env.db.kv_set(cog_mod.BACKFILLED, "2026-11-24")  # history already loaded
    await env.cog.reprice(env.rows, datetime(2026, 11, 24, tzinfo=UTC))
    archived.send.assert_not_awaited()
    assert env.channel.send.await_count == 32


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
    standings.category = None
    standings.send = AsyncMock(return_value=SimpleNamespace(id=1))
    guild = SimpleNamespace(name="g", text_channels=[standings], emojis=[])
    await refresh_standings(env.bot, cast(Any, guild))
    assert dispatched == [("standings_updated", (env.rows,))]


async def test_trading_needs_onboarding(env):
    text = await reply(env, env.cog.buy, "CHI", 1)
    assert "onboarding" in text


async def test_buy_and_sell_through_the_commands(env):
    await onboard(env.db, 5)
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
    await onboard(env.db, 5)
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
    await onboard(env.db, 5)
    await live_game(env, intermission=True)  # the score so far is known
    assert "game is on" in await reply(env, env.cog.buy, "MIN", 1)


async def test_a_floor_team_game_closes_every_team(env):
    """VAN has the fixture's fewest points (price 1): its result shifts every
    price, so no team trades until the standings count it."""
    await onboard(env.db, 5)
    assert market.floor_teams(await env.cog.current_prices()) == {"VAN"}
    await live_game(env, intermission=False, away="VAN", home="SEA")
    text = await reply(env, env.cog.buy, "TOR", 1)
    assert "isn't trading right now" in text and "VAN (lowest-priced" in text
    assert "game is on" in await reply(env, env.cog.sell, "SEA", None)


async def test_portfolio_and_leaderboard(env):
    await onboard(env.db, 5)
    await reply(env, env.cog.buy, "CHI", 1)
    embed = await reply(env, env.cog.portfolio)
    assert {f.name for f in embed.fields} == {"Cash", "Net worth", "Shares"}
    inter = interaction()
    await cast(Any, env.cog.leaderboard.callback)(env.cog, inter)
    board = inter.followup.send.await_args.kwargs["embed"]
    assert board.description.startswith("1. <@5> · **100**")


async def settled_bet(db, user_id: int, stake: int, won: bool) -> None:
    """A settled one-leg bet at 2.00 (vezina.parlays.store)."""
    leg = Leg(1, "BOS", "TOR", NOW, Selection(MONEYLINE, "TOR"), 2000, "dk", NOW, "nhl", "1")
    await stocks.account(db, user_id)
    placed = await bets.place(db, user_id, Slip((leg,), stake), max_open=10, at=NOW)
    await bets.grade_leg(db, placed.id, 1, WON if won else LOST)
    await bets.settle(db, placed.id)


async def test_one_leaderboard_by_net_worth_with_betting_profit_while_betting_is_on(env):
    """vezina-l09: /leaderboard ranks the shared points by net worth (as
    /stocks portfolio counts it) and, with [parlays] enabled, shows each
    member's betting profit; off, it mentions only open bets left over."""
    await onboard(env.db, 5)
    await reply(env, env.cog.buy, "CHI", 1)
    await settled_bet(env.db, 6, 10, won=True)  # 110 cash
    await settled_bet(env.db, 7, 20, won=False)  # 80 cash
    open_bet = Leg(2, "COL", "MIN", NOW, Selection(MONEYLINE, "MIN"), 2000, "dk", NOW, "nhl", "2")
    still_open = await bets.place(env.db, 7, Slip((open_bet,), 30), max_open=10, at=NOW)
    price = await env.cog.current_prices()
    assert (await stocks.account(env.db, 5)).worth(price) == 100
    env.bot.config.parlays.enabled = True
    inter = interaction()
    await cast(Any, env.cog.leaderboard.callback)(env.cog, inter)
    call = inter.followup.send.await_args
    board = call.kwargs["embed"]
    assert call.kwargs["ephemeral"] is False and board.title == "Leaderboard"
    assert board.description.splitlines() == [
        "1. <@6> · **110** · bets +10",
        "2. <@5> · **100** · bets +0",
        "3. <@7> · **80** · bets -20",
    ]
    assert board.footer.text == cog_mod.LEADERBOARD_BETTING
    env.bot.config.parlays.enabled = False
    inter = interaction()
    await cast(Any, env.cog.leaderboard.callback)(env.cog, inter)
    board = inter.followup.send.await_args.kwargs["embed"]
    assert board.description.splitlines() == [
        "1. <@6> · **110**",
        "2. <@5> · **100**",
        "3. <@7> · **80**",  # 50 cash and the open bet at its stake
    ]
    assert board.footer.text == cog_mod.LEADERBOARD_OPEN_BETS  # it counts: say so
    await bets.grade_leg(env.db, still_open.id, 1, LOST)
    await bets.settle(env.db, still_open.id)
    inter = interaction()
    await cast(Any, env.cog.leaderboard.callback)(env.cog, inter)
    board = inter.followup.send.await_args.kwargs["embed"]
    assert board.description.splitlines()[-1] == "3. <@7> · **50**"
    assert "bet" not in f"{board.title} {board.description} {board.footer.text}".lower()


async def test_portfolio_can_be_public_without_pings(env):
    await onboard(env.db, 5)
    inter = fake_interaction(user=SimpleNamespace(id=5, display_name="Ann"))
    await cast(Any, env.cog.portfolio.callback)(env.cog, inter, public=True)
    assert inter.response.deferred == [{"ephemeral": False, "thinking": True}]
    call = inter.followup.send.await_args
    assert call.kwargs["ephemeral"] is False and call.kwargs["embed"].title == "Ann's portfolio"
    assert call.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    refused = interaction(user_id=6)  # not onboarded: told privately
    refused.delete_original_response = AsyncMock()
    await cast(Any, env.cog.portfolio.callback)(env.cog, refused, public=True)
    refused.delete_original_response.assert_awaited_once()
    assert refused.followup.send.await_args.kwargs["ephemeral"] is True


async def test_portfolio_shows_open_bets_counted_in_net_worth(env):
    from vezina.parlays import store as parlays
    from vezina.parlays.rules import MONEYLINE, Leg, Selection, Slip

    await onboard(env.db, 5)
    await stocks.account(env.db, 5)
    leg = Leg(1, "BOS", "TOR", NOW, Selection(MONEYLINE, "TOR"), 1909, "dk", NOW, "p", "e1")
    await parlays.place(env.db, 5, Slip((leg,), 40), max_open=10)
    embed = await reply(env, env.cog.portfolio)
    fields = {f.name: f.value for f in embed.fields}
    assert (fields["Cash"], fields["Open bets"], fields["Net worth"]) == ("60", "40 staked", "100")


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
    spec = build_spec(Config())
    stocks_category = next(c for c in spec.categories if c.name == names.STOCKS)
    assert [c.name for c in stocks_category.channels] == [names.THE_BOOKS, names.TICKERS]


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


async def test_chart_command_is_private(env):
    await env.cog.reprice(env.rows, datetime(2026, 11, 24, tzinfo=UTC))
    inter = interaction()
    await cast(Any, env.cog.chart_command.callback)(env.cog, inter, "Blackhawks")
    call = inter.followup.send.await_args
    assert call.kwargs["ephemeral"] is True
    assert call.kwargs["file"].filename == "ticker-chi.png"

    unknown = interaction()
    await cast(Any, env.cog.chart_command.callback)(env.cog, unknown, "Nowhere")
    assert "Unknown team" in unknown.followup.send.await_args.args[0]


async def test_chart_png_draws_a_real_chart():
    """The one real drawing here (env stubs it): the cog's call fits chart.render."""
    history = [(NOW - timedelta(days=1), 100), (NOW, 104)]
    png = await cog_mod.chart_png(cog_mod.TEAMS[0], history, NOW)
    assert png.startswith(b"\x89PNG")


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


async def test_a_game_counted_while_the_bot_was_offline_reopens_once_seen_final(env):
    """D3: down from before puck drop until the standings counted the game, the bot
    first sees it still "live" and the fresh standings already counting it. The
    count before it comes from the standings seen just before puck drop, so trading
    reopens once the live loop sees the final, not 12 h after puck drop."""
    await chi_min_game(env)
    await env.cog.reprice(env.rows, START - timedelta(minutes=10))  # then offline
    await games.update(env.db, 9, state="live")
    back = START + timedelta(hours=3, minutes=30)
    await env.cog.reprice(played(env.rows, "CHI", "MIN"), back)  # before the live tick
    assert cog_mod._json(await env.db.kv_get(cog_mod.PREGAME_GP))["9"] == {
        r.abbrev: r.games_played for r in env.rows if r.abbrev in ("CHI", "MIN")
    }
    await games.update(env.db, 9, state="final", final_at=back + timedelta(minutes=1))
    assert await env.cog.closed("CHI", back + timedelta(minutes=2)) is None
    assert await env.cog.closed("MIN", back + timedelta(minutes=2)) is None


async def test_standings_seen_long_before_puck_drop_are_not_trusted_for_the_count(env):
    """Fail-safe side of D3: standings older than SNAPSHOT_TRUSTED at puck drop may
    miss an earlier game of the team (CHI played and was counted while the bot was
    offline): the count before is the fresh one, so a final the standings haven't
    counted yet keeps CHI closed instead of reopening it on a known result."""
    await chi_min_game(env)
    long_before = START - market.SNAPSHOT_TRUSTED - timedelta(minutes=1)
    await env.cog.reprice(env.rows, long_before)  # then offline
    once = played(env.rows, "CHI", "MIN")  # an earlier game, counted meanwhile
    await env.cog.reprice(once, START + timedelta(minutes=5))  # back, this game in progress
    final_at = START + timedelta(hours=2, minutes=30)
    await games.update(env.db, 9, state="final", final_at=final_at)
    after = final_at + timedelta(minutes=10)
    await env.cog.reprice(once, after)  # the standings lag the final
    assert "standings count it" in (await env.cog.closed("CHI", after) or "")
    await env.cog.reprice(played(once, "CHI", "MIN"), after + timedelta(minutes=5))
    assert await env.cog.closed("CHI", after + timedelta(minutes=5)) is None


async def test_games_played_snapshot_carries_when_it_was_seen(env):
    raw = await env.db.kv_get(cog_mod.GAMES_PLAYED)
    assert cog_mod.load_games_played(raw) == (None, None)
    await env.db.kv_set(cog_mod.BACKFILLED, "2026-11-24")
    await env.cog.reprice(env.rows, T0)
    counts, seen = cog_mod.load_games_played(await env.db.kv_get(cog_mod.GAMES_PLAYED))
    assert seen == T0 and counts == {r.abbrev: r.games_played for r in env.rows}
    await env.cog.reprice(env.rows, T0 + timedelta(minutes=10))  # unchanged: still re-stamped
    _, seen = cog_mod.load_games_played(await env.db.kv_get(cog_mod.GAMES_PLAYED))
    assert seen == T0 + timedelta(minutes=10)
    # the bare {team: games_played} an older version stored: counts, no time
    assert cog_mod.load_games_played('{"CHI": 20}') == ({"CHI": 20}, None)


@pytest.mark.parametrize(("game_type", "closes"), [(1, False), (2, True), (3, False), (None, True)])
async def test_only_regular_season_games_close_trading(env, game_type, closes):
    """D4: the standings count regular-season games only, so a preseason or playoff
    game would wait 12 h for a count that never comes (a floor team's: every team).
    A game of unknown type closes, as before."""
    await onboard(env.db, 5)
    assert market.floor_teams(await env.cog.current_prices()) == {"VAN"}
    now = datetime.now(UTC)
    game = ScheduledGame(9, "VAN", "SEA", now - timedelta(minutes=40), "LIVE")
    await games.upsert(env.db, dataclasses.replace(game, game_type=game_type))
    clock = GameClock(2, "REG", "10:00", True, False)
    env.bot.nhl.play_by_play.return_value = dataclasses.replace(env.feed, state="LIVE", clock=clock)
    for team in ("VAN", "TOR"):  # its own game, and the floor team's
        text = await reply(env, env.cog.buy, team, 1)
        assert ("isn't trading right now" in text) is closes, text


async def test_standings_missing_a_team_move_no_price(env):
    """A malformed row is skipped (nhl.models.parse_standings): without VAN, the
    lowest team, every other price would drop for one refresh. Such standings
    change no price and don't count as seen (see started_games)."""
    await env.db.kv_set(cog_mod.BACKFILLED, "2026-11-24")
    await env.cog.reprice(env.rows, T0)
    before = await stocks.latest_prices(env.db)
    partial = [r for r in played(env.rows, "CHI") if r.abbrev != "VAN"]
    result = await env.cog.reprice(partial, T0 + timedelta(minutes=10))
    assert result.changed == [] and result.drawn == 0
    assert await stocks.latest_prices(env.db) == before
    _, seen = cog_mod.load_games_played(await env.db.kv_get(cog_mod.GAMES_PLAYED))
    assert seen == T0


async def test_a_long_standings_outage_keeps_a_finished_game_closed(env):
    """D4: with the standings unavailable for more than ENDED_WINDOW after puck drop,
    the result is known but not in the price: the game stays followed (and its
    team closed) until the standings are back, instead of reopening at 12 h."""
    await chi_min_game(env)
    await env.cog.reprice(env.rows, START + timedelta(minutes=5))  # the last standings for a while
    await games.update(env.db, 9, state="final", final_at=START + timedelta(hours=2, minutes=30))
    await games.mark_archived(env.db, 9)
    late = START + cog_mod.ENDED_WINDOW + timedelta(hours=1)
    assert "standings count it" in (await env.cog.closed("CHI", late) or "")
    assert "standings count it" in (await env.cog.closed("MIN", late + timedelta(hours=12)) or "")
    back = late + timedelta(hours=12, minutes=10)
    await env.cog.reprice(played(env.rows, "CHI", "MIN"), back)  # the standings are back
    assert await env.cog.closed("CHI", back) is None
    assert cog_mod._json(await env.db.kv_get(cog_mod.PREGAME_GP)) == {}  # forgotten again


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
    await stocks.account(env.db, 5)
    await stocks.account(env.db, 6)
    await env.db.execute("UPDATE user_profile SET left_at = ? WHERE user_id = 6", ("2026-11-01",))
    assert [u for u, _ in await stocks.leaderboard(env.db, price)] == [5]


async def test_payday_pays_everyone_silently_once(env):
    """vezina-cn3: 25 points at 9:00 Mountain, no message to anyone."""
    await stocks.account(env.db, 5)
    payday = datetime(2027, 1, 10, 16, tzinfo=UTC)  # 9:00 MST
    await env.cog.pay_income(payday)
    await env.cog.pay_income(payday + timedelta(minutes=1))
    assert (await stocks.account(env.db, 5)).cash == market.STARTING + market.DAILY_INCOME
    env.channel.send.assert_not_awaited()
