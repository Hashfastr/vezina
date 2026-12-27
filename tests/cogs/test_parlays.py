import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import httpx
import pytest

from tests.fakes import (
    FakeChannel,
    FakeMessage,
    fake_interaction,
    fake_member,
    frozen_datetime,
    invoke_checked,
    not_found,
)
from vezina.cogs import parlays as cog_mod
from vezina.config import Config, ParlaysConfig
from vezina.contracts.players import Player
from vezina.nhl.models import ScheduledGame
from vezina.odds.cache import Event, Price, PropPrice, PropQuote, Quote
from vezina.odds.providers import NHLGame
from vezina.odds.service import PROPS_UNAVAILABLE, OddsBoard, OddsStatus, PropBoard
from vezina.onboarding import store as profiles
from vezina.parlays import store as parlays
from vezina.parlays.rules import (
    LOST,
    MONEYLINE,
    OPEN,
    OVER,
    PUCKLINE,
    TOTAL,
    VOID,
    WON,
    Leg,
    Selection,
    Slip,
)
from vezina.parlays.slip import PARLAY, PROPS, SAME_GAME
from vezina.parlays.view import SAME_GAME_ONE_LEG
from vezina.permissions import NOT_MODERATOR
from vezina.services.cooldowns import Cooldown
from vezina.stocks import market
from vezina.stocks import store as stocks

NOW = datetime(2026, 12, 27, 6, tzinfo=UTC)
START = NOW - timedelta(hours=4)
A, B = 2026020500, 2026020501  # BOS @ TOR, COL @ MIN


def leg(game_id: int, selection: Selection, odds_milli: int = 2000) -> Leg:
    away, home = ("BOS", "TOR") if game_id == A else ("COL", "MIN")
    return Leg(
        game_id=game_id,
        away=away,
        home=home,
        start=START,
        selection=selection,
        odds_milli=odds_milli,
        bookmaker="draftkings",
        priced_at=START - timedelta(hours=1),
        provider="nhl",
        event_id=str(game_id),
    )


def landing(game_id: int, away_goals=None, home_goals=None, state="OFF", schedule="OK"):
    away, home = ("BOS", "TOR") if game_id == A else ("COL", "MIN")
    return {
        "id": game_id,
        "gameState": state,
        "gameScheduleState": schedule,
        "awayTeam": {"abbrev": away, "score": away_goals},
        "homeTeam": {"abbrev": home, "score": home_goals},
    }


async def bet(db, *legs: Leg, user_id: int = 1, stake: int = 10, public: bool = False):
    await stocks.account(db, user_id)
    placed = await parlays.place(db, user_id, Slip(legs, stake), max_open=10, at=START)
    if public:
        await parlays.set_message(db, placed.id, 77, 900 + placed.id)
    return placed


async def cash(db, user_id: int = 1) -> int:
    row = await db.fetchone("SELECT cash FROM stock_accounts WHERE user_id = ?", (user_id,))
    return row["cash"]


@pytest.fixture
def env(db):
    results: dict[int, Any] = {}

    async def fetch_landing(game_id):
        found = results.get(game_id)
        if isinstance(found, BaseException):
            raise found
        if found is None:
            raise httpx.ConnectError("no result")
        return found

    channel = FakeChannel("stocks-chat", cid=77)
    user = SimpleNamespace(send=AsyncMock())
    bot = SimpleNamespace(
        db=db,
        config=Config(),
        nhl=SimpleNamespace(landing=AsyncMock(side_effect=fetch_landing)),
        journal=MagicMock(),
        get_partial_messageable=lambda cid: channel,
        get_user=lambda uid: user,
        fetch_user=AsyncMock(return_value=user),
    )
    odds = SimpleNamespace(close=AsyncMock())
    cog = cog_mod.Parlays(cast(Any, bot), odds=cast(Any, odds))
    return SimpleNamespace(cog=cog, bot=bot, results=results, channel=channel, user=user)


def journaled(env, kind: str) -> list[dict]:
    return [c.kwargs for c in env.bot.journal.write.call_args_list if c.args[0] == kind]


async def test_a_final_game_settles_singles_and_parlays(env, db):
    single = await bet(db, leg(A, Selection(MONEYLINE, "TOR"), 1666))
    total = await bet(db, leg(A, Selection(TOTAL, OVER, 6.5), 1909), stake=20)
    parlay = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), leg(B, Selection(MONEYLINE, "COL")))
    env.results[A] = landing(A, 2, 3)
    await env.cog.on_game_final(A)
    won = await parlays.get(db, single.id)
    lost = await parlays.get(db, total.id)
    still = await parlays.get(db, parlay.id)
    assert won and (won.status, won.payout) == (WON, 16)  # 10 x 1.666
    assert lost and (lost.status, lost.payout) == (LOST, 0)
    assert still and still.status == OPEN and still.legs[0].grade == WON
    assert await cash(db) == market.STARTING - 40 + 16
    env.results[B] = landing(B, 4, 3)
    await env.cog.sweep(NOW)
    done = await parlays.get(db, parlay.id)
    assert done and (done.status, done.payout) == (WON, 40)  # 10 x 2.0 x 2.0
    assert await cash(db) == market.STARTING - 40 + 16 + 40
    settled = journaled(env, "parlay_settled")
    assert [(r["parlay_id"], r["status"], r["payout"]) for r in settled] == [
        (single.id, WON, 16),
        (total.id, LOST, 0),
        (parlay.id, WON, 40),
    ]
    assert all(c.kwargs["line"] is None for c in env.bot.journal.write.call_args_list)


async def test_a_lost_leg_settles_the_parlay_at_once(env, db):
    placed = await bet(db, leg(A, Selection(MONEYLINE, "BOS")), leg(B, Selection(MONEYLINE, "COL")))
    env.results[A] = landing(A, 1, 3)
    await env.cog.sweep(NOW)  # game B not final: no result yet
    lost = await parlays.get(db, placed.id)
    assert lost and lost.status == LOST and lost.legs[1].grade is None
    env.results[B] = landing(B, 4, 3)
    await env.cog.sweep(NOW)  # B's leg is still graded, for the slip
    after = await parlays.get(db, placed.id)
    assert after and after.legs[1].grade == WON and after.payout == 0
    assert await cash(db) == market.STARTING - 10


async def test_push_and_void_legs_drop_out_and_all_void_refunds(env, db, nhl_fixture):
    reduced = await bet(
        db, leg(A, Selection(PUCKLINE, "TOR", -2.0)), leg(B, Selection(MONEYLINE, "COL"), 2500)
    )
    refund = await bet(db, leg(A, Selection(TOTAL, OVER, 5.0)), user_id=2)
    env.results[A] = landing(A, 1, 3, schedule="OK")  # TOR by exactly 2: push; 4 goals: under
    # COL 4-3 in the shootout (the recorded game, served under B's id)
    env.results[B] = {**nhl_fixture("landing_shootout"), "id": B}
    await env.cog.sweep(NOW)
    single = await parlays.get(db, reduced.id)
    assert single and (single.status, single.payout) == (WON, 25)  # pays as a straight bet
    lost = await parlays.get(db, refund.id)
    assert lost and lost.status == LOST
    voided = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), user_id=3)
    await parlays.grade_leg(db, voided.id, 1, VOID, at=NOW)  # e.g. a postponement
    await env.cog.sweep(NOW)
    refunded = await parlays.get(db, voided.id)
    assert refunded and (refunded.status, refunded.payout) == (VOID, 10)
    assert await cash(db, 3) == market.STARTING


async def test_a_postponed_game_voids_its_legs(env, db):
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), leg(B, Selection(MONEYLINE, "COL")))
    env.results[A] = landing(A, state="FUT", schedule="PPD")
    env.results[B] = landing(B, 2, 1)
    await env.cog.sweep(NOW)
    after = await parlays.get(db, placed.id)
    assert after and [p.grade for p in after.legs] == [VOID, WON]
    assert (after.status, after.payout) == (WON, 20)
    [void] = journaled(env, "parlay_leg_void")
    assert (void["game_id"], void["reason"]) == (A, "postponed or cancelled")


async def test_a_game_never_final_voids_after_void_after_hours(env, db):
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    env.results[A] = landing(A, state="LIVE")
    await env.cog.sweep(START + timedelta(hours=47))
    assert (await parlays.get(db, placed.id)).status == OPEN  # type: ignore[union-attr]
    await env.cog.sweep(START + timedelta(hours=48))
    refunded = await parlays.get(db, placed.id)
    assert refunded and refunded.status == VOID and await cash(db) == market.STARTING
    assert journaled(env, "parlay_leg_void")[0]["reason"] == "not final in time"


async def test_a_restart_between_grading_and_settling_pays_once(env, db):
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    await parlays.grade_leg(db, placed.id, 1, WON, at=NOW)  # then the bot stopped
    await env.cog.sweep(NOW)
    await env.cog.sweep(NOW)
    env.results[A] = landing(A, 2, 3)
    await env.cog.on_game_final(A)  # a late event: nothing left to grade
    assert await cash(db) == market.STARTING - 10 + 20
    assert len(journaled(env, "parlay_settled")) == 1
    env.bot.nhl.landing.assert_not_awaited()  # no pending legs: no NHL call


async def test_the_nhl_unreachable_grades_nothing(env, db):
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    env.results[A] = httpx.ConnectError("down")
    await env.cog.sweep(NOW)
    env.results[A] = {"id": A}  # unreadable
    await env.cog.sweep(NOW)
    env.results[A] = httpx.HTTPStatusError(
        "gone", request=httpx.Request("GET", "x"), response=httpx.Response(404)
    )
    await env.cog.sweep(NOW)  # no such game: pending until void_after_hours
    assert (await parlays.get(db, placed.id)).status == OPEN  # type: ignore[union-attr]
    await env.cog.sweep(START + timedelta(hours=48))
    assert (await parlays.get(db, placed.id)).status == VOID  # type: ignore[union-attr]


async def test_a_public_slip_is_edited_as_legs_are_graded(env, db):
    placed = await bet(
        db, leg(A, Selection(MONEYLINE, "TOR")), leg(B, Selection(MONEYLINE, "COL")), public=True
    )
    message = FakeMessage(900 + placed.id)
    env.channel.messages[message.id] = message
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    legs = message.embed.description if message.embed else ""
    assert "✅ BOS @ TOR" in legs and "⏳ COL @ MIN" in legs
    env.results[B] = landing(B, 1, 2)
    await env.cog.sweep(NOW)
    slip = message.embed
    assert slip is not None and "❌ COL @ MIN" in (slip.description or "")
    assert slip.fields[-1].value == "Lost: 10 points"
    env.user.send.assert_not_awaited()  # a public bet isn't DM'd


async def test_a_private_bet_is_dmed_when_it_settles(env, db):
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    env.user.send.assert_awaited_once()
    text = env.user.send.await_args.args[0]
    assert text == f"Your single #{placed.id} has settled. Won: paid 20 points (+10)."
    assert env.user.send.await_args.kwargs["embed"].title == f"Single #{placed.id}"


async def test_dms_can_be_turned_off(env, db):
    env.bot.config = Config(parlays=ParlaysConfig(dm_results=False))
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    env.user.send.assert_not_awaited()
    assert await cash(db) == market.STARTING + 10


async def test_discord_failures_never_block_settlement(env, db):
    public = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), public=True)  # message gone
    private = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), user_id=2)
    gone = SimpleNamespace(edit=AsyncMock(side_effect=not_found("Unknown Message")))
    env.bot.get_partial_messageable = lambda cid: SimpleNamespace(
        get_partial_message=lambda mid: gone
    )
    env.user.send.side_effect = discord.Forbidden(MagicMock(status=403), "DMs closed")
    env.bot.get_user = lambda uid: None
    env.bot.fetch_user.side_effect = not_found()  # the owner's account is gone too
    env.results[A] = landing(A, 2, 3)
    await env.cog.on_game_final(A)
    for placed in public, private:
        settled = await parlays.get(db, placed.id)
        assert settled and settled.status == WON
    gone.edit.assert_awaited_once()  # tried, failed, logged
    env.bot.get_user = lambda uid: env.user
    env.bot.fetch_user.side_effect = None
    late = await bet(db, leg(B, Selection(MONEYLINE, "COL")), user_id=3)
    env.results[B] = landing(B, 3, 1)
    await env.cog.sweep(NOW)  # DMs closed: logged, not raised
    assert (await parlays.get(db, late.id)).status == WON  # type: ignore[union-attr]


async def test_a_failing_listener_is_logged_not_raised(env, db, caplog):
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    env.bot.nhl.landing.side_effect = RuntimeError("bug")
    with caplog.at_level("ERROR"):
        await env.cog.on_game_final(A)
        await env.cog.sweep(NOW)
    assert caplog.text.count("settling bets on game") == 2


async def test_cog_unload_closes_the_odds_service(env):
    env.cog.odds_loop.cancel = MagicMock()
    await env.cog.cog_unload()
    env.cog.odds.close.assert_awaited_once()


async def test_network_errors_on_slips_and_dms_never_block_settlement(env, db):
    public = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), public=True)
    private = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), user_id=2)
    flaky = SimpleNamespace(edit=AsyncMock(side_effect=TimeoutError()))
    env.bot.get_partial_messageable = lambda cid: SimpleNamespace(
        get_partial_message=lambda mid: flaky
    )
    env.user.send.side_effect = OSError("connection reset")
    env.results[A] = landing(A, 2, 3)
    await env.cog.on_game_final(A)
    for placed in public, private:
        settled = await parlays.get(db, placed.id)
        assert settled and settled.status == WON
    flaky.edit.assert_awaited_once()
    env.user.send.assert_awaited_once()


async def test_a_landing_of_another_game_grades_nothing(env, db):
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    env.results[A] = landing(B, 2, 3)  # the NHL answered with another game
    await env.cog.sweep(NOW)
    after = await parlays.get(db, placed.id)
    assert after and after.status == OPEN and after.legs[0].grade is None


async def test_the_journal_says_why_a_leg_was_voided(env, db):
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    env.results[A] = {**landing(A, 2, 3), "awayTeam": {"abbrev": "NYR", "score": 2}}
    await env.cog.sweep(NOW)
    [void] = journaled(env, "parlay_leg_void")
    assert void["reason"] == "the game's teams don't match the leg"


# ---- commands ---------------------------------------------------------------


@pytest.fixture
def cmd(db):
    """The cog with its commands' world: odds two hours before two games, the
    NHL's schedule, a channel that refuses pings."""
    now = datetime.now(UTC)
    start = now + timedelta(hours=2)

    def quotes(tor_odds: int = 1666, priced=now - timedelta(minutes=5)):
        def q(game_id, market, outcome, point, odds):
            away, home = ("BOS", "TOR") if game_id == A else ("COL", "MIN")
            event = Event("nhl", str(game_id), away, home, start, game_id)
            return Quote(event, Price(event.event_id, market, outcome, point, odds, "dk"), priced)

        return (
            q(A, MONEYLINE, "BOS", None, 2300),
            q(A, MONEYLINE, "TOR", None, tor_odds),
            q(A, TOTAL, OVER, 6.5, 1909),
            q(A, TOTAL, "under", 6.5, 1909),
            q(B, MONEYLINE, "COL", None, 1800),
            q(B, MONEYLINE, "MIN", None, 2050),
        )

    def board(*args, **kwargs):
        shown = quotes(*args, **kwargs)
        return OddsBoard(shown, min(q.fetched_at for q in shown), False, None)

    odds = SimpleNamespace(
        close=AsyncMock(),
        fresh_quotes=AsyncMock(return_value=board()),
        quotes=AsyncMock(return_value=list(quotes())),
        is_fresh=AsyncMock(return_value=True),
        status=AsyncMock(),
        # player props (vezina-bra): none until a test gives some
        props_offered=lambda: False,
        prop_quotes=AsyncMock(return_value=[]),
        fresh_props=AsyncMock(return_value=PropBoard(A, (), None, "No player props.")),
        nhl_games=AsyncMock(
            return_value=[NHLGame(A, "BOS", "TOR", start), NHLGame(B, "COL", "MIN", start)]
        ),
        game_players=AsyncMock(return_value=None),  # the rosters, for the panel's props
    )
    schedule = [
        ScheduledGame(A, "BOS", "TOR", start, "FUT"),
        ScheduledGame(B, "COL", "MIN", start, "PRE"),
    ]
    channel = FakeChannel("stocks-chat", cid=77, no_pings=True)
    stocks_cog = SimpleNamespace(current_prices=AsyncMock(return_value={"TOR": 30}))
    bot = SimpleNamespace(
        db=db,
        config=Config(),
        nhl=SimpleNamespace(schedule=AsyncMock(return_value=schedule)),
        journal=MagicMock(),
        get_cog=lambda name: None,
        get_partial_messageable=lambda cid: channel,
        get_user=lambda uid: None,
        fetch_user=AsyncMock(),
    )
    cog = cog_mod.Parlays(cast(Any, bot), odds=cast(Any, odds))
    cog.placing = Cooldown(timedelta(0))  # the placing cooldown has its own tests
    return SimpleNamespace(
        cog=cog,
        bot=bot,
        db=db,
        odds=odds,
        board=board,
        channel=channel,
        schedule=schedule,
        start=start,
        stocks_cog=stocks_cog,
    )


def user(user_id: int = 1, **kw):
    return SimpleNamespace(
        id=user_id, display_name=f"member{user_id}", mention=f"<@{user_id}>", **kw
    )


def asker(cmd, user_id: int = 1, **kw):
    return fake_interaction(
        user=user(user_id, **kw),
        channel=cmd.channel,
        client=cmd.bot,
        created_at=datetime.now(UTC),
    )


async def onboard(db, user_id: int = 1):
    await profiles.assume_defaults(db, user_id)
    await profiles.complete_onboarding(db, user_id)


TOR_ML = f"{A}:ml:TOR:"
COL_ML = f"{B}:ml:COL:"


def edited(inter) -> dict:
    return inter.edit_original_response.await_args.kwargs


async def test_odds_command_private_and_public(cmd):
    inter = asker(cmd)
    await cmd.cog.odds_command.callback(cmd.cog, inter)
    assert inter.response.deferred == [{"ephemeral": True, "thinking": True}]
    call = inter.followup.send.await_args
    embed = call.kwargs["embed"]
    assert call.kwargs["ephemeral"] is True
    names = [f.name for f in embed.fields]
    assert len(names) == 2 and names[0].startswith("BOS @ TOR")
    assert "Moneyline: BOS +130 (2.30) · TOR -150 (1.666)" in embed.fields[0].value
    assert "Total: Over 6.5" in embed.fields[0].value and "dk" in embed.fields[0].value
    assert "Prices 5 min old" in embed.description
    assert "/parlay props" not in embed.description  # no props offered
    public = asker(cmd)
    await cmd.cog.odds_command.callback(cmd.cog, public, team="Wild", public=True)
    call = public.followup.send.await_args
    assert call.kwargs["ephemeral"] is False
    assert call.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    assert [f.name[:9] for f in call.kwargs["embed"].fields] == ["COL @ MIN"]


async def test_odds_command_refuses_privately(cmd):
    inter = asker(cmd)
    inter.delete_original_response = AsyncMock()
    await cmd.cog.odds_command.callback(cmd.cog, inter, team="nope", public=True)
    inter.delete_original_response.assert_awaited_once()  # the public "thinking" message
    call = inter.followup.send.await_args
    assert "Unknown team" in call.args[0] and call.kwargs["ephemeral"] is True


async def test_open_history_and_leaderboard_render(cmd):
    db = cmd.db
    single = await bet(db, leg(A, Selection(MONEYLINE, "TOR"), 1666), stake=30)
    lost = await bet(db, leg(B, Selection(MONEYLINE, "COL")), stake=10)
    still = await bet(db, leg(A, Selection(TOTAL, OVER, 6.5)), leg(B, Selection(MONEYLINE, "MIN")))
    await parlays.grade_leg(db, single.id, 1, WON)
    await parlays.settle(db, single.id)
    await parlays.grade_leg(db, lost.id, 1, LOST)
    await parlays.settle(db, lost.id)
    inter = asker(cmd)
    await cmd.cog.open_command.callback(cmd.cog, inter)
    embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.title == "Your open bets" and [f.name.split(" ·")[0] for f in embed.fields] == [
        f"2-leg parlay #{still.id}"
    ]
    assert "⏳ BOS @ TOR: **Over 6.5**" in embed.fields[0].value
    inter = asker(cmd)
    await cmd.cog.history_command.callback(cmd.cog, inter, public=True)
    call = inter.followup.send.await_args
    assert call.kwargs["ephemeral"] is False and "allowed_mentions" in call.kwargs
    embed = call.kwargs["embed"]
    assert embed.title == "member1's betting history"
    assert [f.name.split(" ·")[0] for f in embed.fields] == [
        f"Single #{lost.id}",
        f"Single #{single.id}",
    ]
    assert "Record (W-L-P) **1-1-0** · staked 40 · returned 49 · profit +9" in embed.description
    assert f"Best hit: single #{single.id}, 49 points on 30 (+19)" in embed.description
    inter = asker(cmd)
    await cmd.cog.leaderboard.callback(cmd.cog, inter)
    call = inter.followup.send.await_args
    assert call.kwargs["ephemeral"] is False
    assert call.kwargs["embed"].description == "1. <@1> · **+9**"


async def test_leaderboard_error_is_private(cmd, monkeypatch):
    monkeypatch.setattr(parlays, "leaderboard", AsyncMock(side_effect=RuntimeError("db")))
    inter = asker(cmd)
    inter.delete_original_response = AsyncMock()
    await cmd.cog.leaderboard.callback(cmd.cog, inter)
    inter.delete_original_response.assert_awaited_once()
    assert inter.followup.send.await_args.kwargs["ephemeral"] is True


async def test_balance_is_the_one_wallet(cmd):
    inter = asker(cmd)
    await cmd.cog.balance.callback(cmd.cog, inter)
    assert "Finish onboarding" in inter.followup.send.await_args.args[0]
    await onboard(cmd.db)
    await stocks.account(cmd.db, 1)
    await stocks.buy(cmd.db, 1, "TOR", 2, {"TOR": 30})
    await bet(cmd.db, leg(A, Selection(MONEYLINE, "TOR"), 1666), stake=10)
    cmd.bot.get_cog = lambda name: None  # no stocks cog: the stored prices
    await stocks.record_prices(cmd.db, {"TOR": 35}, datetime.now(UTC))
    inter = asker(cmd)
    await cmd.cog.balance.callback(cmd.cog, inter, public=True)
    call = inter.followup.send.await_args
    assert call.kwargs["ephemeral"] is False
    fields = {f.name: f.value for f in call.kwargs["embed"].fields}
    cash_left = market.STARTING - 60 - 10
    assert fields["Cash"] == f"{cash_left} points"
    assert fields["Shares"] == "70 points at current prices"
    assert fields["Open bets"] == "1 open, 10 staked, paying up to 16"
    assert fields["Net worth"] == f"**{cash_left + 70 + 10}** points"


async def test_balance_counts_an_open_bet_after_a_void_at_what_its_other_legs_pay(cmd):
    await onboard(cmd.db)
    placed = await bet(
        cmd.db, leg(A, Selection(MONEYLINE, "TOR"), 1666), leg(B, Selection(MONEYLINE, "COL"))
    )
    assert placed.potential_payout == 33
    await parlays.grade_leg(cmd.db, placed.id, 2, VOID)
    cmd.bot.get_cog = lambda name: None
    await stocks.record_prices(cmd.db, {"TOR": 35}, datetime.now(UTC))
    inter = asker(cmd)
    await cmd.cog.balance.callback(cmd.cog, inter)
    fields = {f.name: f.value for f in inter.followup.send.await_args.kwargs["embed"].fields}
    assert fields["Open bets"] == "1 open, 10 staked, paying up to 16"  # 1.666 alone


async def test_balance_prices_shares_through_the_stocks_cog(cmd):
    """It fetches the standings when no price is stored yet. Not a Stocks: the
    loaded cog's class isn't the one parlays could import."""
    await onboard(cmd.db)
    await stocks.account(cmd.db, 1)
    await stocks.buy(cmd.db, 1, "TOR", 2, {"TOR": 25})
    cmd.bot.get_cog = {"Stocks": cmd.stocks_cog}.get
    inter = asker(cmd)
    await cmd.cog.balance.callback(cmd.cog, inter)
    cmd.stocks_cog.current_prices.assert_awaited_once_with()
    fields = {f.name: f.value for f in inter.followup.send.await_args.kwargs["embed"].fields}
    assert fields["Shares"] == "60 points at current prices"  # 2 at the cog's 30


async def test_balance_says_so_when_the_standings_cant_be_fetched(cmd):
    await onboard(cmd.db)
    cmd.stocks_cog.current_prices.side_effect = httpx.ConnectError("down")
    cmd.bot.get_cog = {"Stocks": cmd.stocks_cog}.get
    inter = asker(cmd)
    await cmd.cog.balance.callback(cmd.cog, inter)
    assert inter.followup.send.await_args.args[0] == cog_mod.NHL_DOWN


async def test_void_is_for_moderators_and_refunds_with_a_mod_log_line(cmd):
    placed = await bet(cmd.db, leg(A, Selection(MONEYLINE, "TOR")), stake=25)
    member = fake_interaction(user=fake_member(5), client=cmd.bot)
    assert not await invoke_checked(cmd.cog.void, cmd.cog, member, placed.id, "palpable")
    assert member.sent == [(NOT_MODERATOR, {"ephemeral": True})]
    mod = fake_interaction(
        user=fake_member(9, perms=discord.Permissions(manage_guild=True)), client=cmd.bot
    )
    assert await invoke_checked(cmd.cog.void, cmd.cog, mod, placed.id, "palpable error")
    after = await parlays.get(cmd.db, placed.id)
    assert after and (after.status, after.payout, after.void_reason) == (VOID, 25, "palpable error")
    assert await cash(cmd.db) == market.STARTING
    [entry] = journaled(cmd, "parlay_void")
    assert entry["line"].startswith("🚫 <@9> voided <@1>'s single #")
    assert "palpable error" in entry["line"] and entry["moderator_id"] == 9
    assert "Void: 25 points refunded" in mod.followup.send.await_args.args[0]


async def test_void_of_one_leg_and_the_owner_is_told(cmd):
    owner = SimpleNamespace(send=AsyncMock())
    cmd.bot.get_user = lambda uid: owner
    placed = await bet(
        cmd.db, leg(A, Selection(MONEYLINE, "TOR")), leg(B, Selection(MONEYLINE, "COL"))
    )
    mod = fake_interaction(user=fake_member(9), client=cmd.bot)
    await cmd.cog.void.callback(cmd.cog, mod, placed.id, "bad line", 2)
    after = await parlays.get(cmd.db, placed.id)
    assert after and after.status == OPEN and after.legs[1].grade == VOID
    text = owner.send.await_args.args[0]
    assert text.startswith(f"A moderator voided leg 2 of your 2-leg parlay #{placed.id} (bad line)")
    again = fake_interaction(user=fake_member(9), client=cmd.bot)
    await cmd.cog.void.callback(cmd.cog, again, placed.id, "again", 2)
    assert "already graded" in again.followup.send.await_args.args[0]


async def test_void_of_a_decided_bet_settles_it_the_usual_way(cmd):
    owner = SimpleNamespace(send=AsyncMock())
    cmd.bot.get_user = lambda uid: owner
    placed = await bet(cmd.db, leg(A, Selection(MONEYLINE, "TOR")))
    await parlays.grade_leg(cmd.db, placed.id, 1, LOST)  # a restart before it settled
    mod = fake_interaction(user=fake_member(9), client=cmd.bot)
    await cmd.cog.void.callback(cmd.cog, mod, placed.id, "too late")
    assert "already settled (lost)" in mod.followup.send.await_args.args[0]
    assert journaled(cmd, "parlay_settled")[0]["status"] == LOST
    assert owner.send.await_args.args[0].startswith(f"Your single #{placed.id} has settled")
    assert journaled(cmd, "parlay_void") == []


async def test_status_renders_the_odds_service_summary(cmd):
    cmd.odds.status.return_value = OddsStatus(
        provider="nhl",
        fallback=None,
        problem=None,
        last_call=None,
        last_result=None,
        last_ok=None,
        next_call=None,
        metered=None,
    )
    mod = fake_interaction(
        user=fake_member(9, perms=discord.Permissions(manage_guild=True)), client=cmd.bot
    )
    assert await invoke_checked(cmd.cog.status, cmd.cog, mod)
    call = mod.followup.send.await_args
    assert call.kwargs["ephemeral"] is True
    assert call.kwargs["embed"].description.startswith("Odds source: nhl\nLast call: never")
    member = fake_interaction(user=fake_member(5), client=cmd.bot)
    assert not await invoke_checked(cmd.cog.status, cmd.cog, member)


async def test_odds_command_stays_within_discords_embed_limits(cmd):
    at = datetime.now(UTC) - timedelta(minutes=1)
    quotes = []
    for n in range(30):
        event = Event("nhl", str(n), "BOS", "TOR", cmd.start + timedelta(minutes=n), A + n)
        for kind, side, point in (
            (MONEYLINE, "BOS", None),
            (MONEYLINE, "TOR", None),
            (PUCKLINE, "BOS", 1.5),
            (PUCKLINE, "TOR", -1.5),
            (TOTAL, OVER, 6.5),
            (TOTAL, "under", 6.5),
        ):
            price = Price(event.event_id, kind, side, point, 1909, "draftkings")
            quotes.append(Quote(event, price, at))
    cmd.odds.fresh_quotes.return_value = OddsBoard(tuple(quotes), at, False, None)
    inter = asker(cmd)
    await cmd.cog.odds_command.callback(cmd.cog, inter)
    embed = inter.followup.send.await_args.kwargs["embed"]
    assert 0 < len(embed.fields) <= 25 and len(embed) <= 6000
    assert f"{30 - len(embed.fields)} more games: pick a `team`." in embed.description


# ---- [parlays] enabled (vezina-cdq) -------------------------------------------


async def _loaded_bot(tmp_path, enabled: bool):
    """A real Vezina with its databases opened as setup_hook would (odds cache
    only when enabled), and the parlays extension loaded."""
    from vezina.bot import Vezina
    from vezina.config import BotConfig
    from vezina.db import Database
    from vezina.odds import cache as odds_cache

    config = Config(
        bot=BotConfig(db_path=str(tmp_path / "v.sqlite3")),
        parlays=ParlaysConfig(enabled=enabled),
    )
    bot = Vezina(config)
    bot.db = await Database.open(config.bot.db_path)
    bot.nhl = cast(Any, SimpleNamespace(roster=AsyncMock()))  # never called here
    if enabled:
        bot.odds_db = await odds_cache.open_cache(odds_cache.cache_path(config))
    await bot.load_extension("vezina.cogs.parlays")
    return bot


async def test_disabled_parlays_register_no_commands_loops_or_odds_cache(tmp_path):
    bot = await _loaded_bot(tmp_path, enabled=False)
    try:
        assert bot.get_cog("Parlays") is None  # so no odds or settlement loop runs
        assert bot.tree.get_command("parlay") is None
        assert bot.tree.get_command("balance") is None
        assert bot.odds_db is None and not (tmp_path / "odds.sqlite3").exists()
    finally:
        await bot.unload_extension("vezina.cogs.parlays")
        await bot.db.close()


async def test_enabled_parlays_load_as_before(tmp_path):
    bot = await _loaded_bot(tmp_path, enabled=True)
    try:
        cog: Any = bot.get_cog("Parlays")  # load_extension runs the module anew: its own class
        assert cog is not None and type(cog).__name__ == "Parlays"
        assert cog.odds_loop.is_running() and cog.settle_loop.is_running()
        assert cog.odds.odds_db is bot.odds_db
        assert bot.tree.get_command("parlay") is not None
        assert bot.tree.get_command("balance") is not None
        assert (tmp_path / "odds.sqlite3").is_file()
    finally:
        await bot.unload_extension("vezina.cogs.parlays")
        await bot.db.close()
        if bot.odds_db is not None:
            await bot.odds_db.close()


def test_the_cog_refuses_to_start_without_the_odds_cache():
    bot = SimpleNamespace(config=Config(parlays=ParlaysConfig(enabled=True)), db=None, odds_db=None)
    with pytest.raises(RuntimeError, match="enabled"):
        cog_mod.Parlays(cast(Any, bot))


async def test_open_bets_wait_while_disabled_then_settle_once_enabled(env, db):
    """Bets placed while betting was on stay open (stake held, nothing graded)
    with it off; the first sweep once it is back on settles them from the NHL's
    result, or voids them past void_after_hours."""
    finished = await bet(db, leg(A, Selection(MONEYLINE, "TOR"), 1666))
    stale = await bet(db, leg(B, Selection(MONEYLINE, "COL")))
    before = await cash(db)
    # while off: no cog, nothing runs; the bets are untouched
    assert [p.id for p in await parlays.open_for(db, 1)] == [finished.id, stale.id]
    assert await cash(db) == before
    # back on, long after: A ended 2-3 for TOR; B never became final
    env.results[A] = landing(A, 2, 3)
    env.results[B] = landing(B, state="LIVE")
    later = START + timedelta(hours=Config().parlays.void_after_hours + 1)
    await env.cog.sweep(later)
    won, voided = await parlays.get(db, finished.id), await parlays.get(db, stale.id)
    assert won and (won.status, won.payout) == (WON, 16)
    assert voided and (voided.status, voided.payout) == (VOID, 10)
    assert await cash(db) == before + 16 + 10


# ---- player props (vezina-bra) ------------------------------------------------

MATTHEWS = 8479318
MATTHEWS_OVER = f"{A}:pts:{MATTHEWS}:over:1.5"


def with_props(cmd, over: int = 1950, priced: datetime | None = None, problem=None):
    """Auston Matthews' points line in BOS @ TOR, as /parlay props fetched it."""
    priced = priced or datetime.now(UTC) - timedelta(minutes=5)
    event = Event("the-odds-api", "ev-a", "BOS", "TOR", cmd.start, A)

    def q(side: str, odds: int) -> PropQuote:
        price = PropPrice("ev-a", "points", MATTHEWS, "Auston Matthews", side, 1.5, odds, "dk")
        return PropQuote(event, price, priced)

    quotes = (q("over", over), q("under", 1870))
    cmd.odds.props_offered = lambda: True
    cmd.odds.prop_quotes.return_value = list(quotes)
    cmd.odds.fresh_props.return_value = PropBoard(A, quotes, priced, problem)
    return quotes


async def test_props_command_shows_a_games_props(cmd):
    with_props(cmd)
    inter = asker(cmd)
    await cmd.cog.props_command.callback(cmd.cog, inter, str(A))
    [game, _] = cmd.odds.fresh_props.await_args.args
    assert game == NHLGame(A, "BOS", "TOR", cmd.start)
    embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.title.startswith("Player props: BOS @ TOR")
    assert [(f.name, f.value) for f in embed.fields] == [
        ("Points", "Auston Matthews 1.5: Over -105 (1.95) · Under -115 (1.87)")
    ]
    assert "Prices 5 min old" in embed.description and "one leg" in embed.description
    lines = asker(cmd)
    await cmd.cog.odds_command.callback(cmd.cog, lines)  # /parlay odds points at them
    assert "`/parlay props`" in lines.followup.send.await_args.kwargs["embed"].description
    # a team names its next game; a player filter
    by_team = asker(cmd)
    await cmd.cog.props_command.callback(cmd.cog, by_team, "Leafs", player="pastrnak")
    embed = by_team.followup.send.await_args.kwargs["embed"]
    assert embed.fields == [] and "No player props for pastrnak" in embed.description


async def test_props_command_says_why_there_are_none(cmd):
    cmd.odds.fresh_props.return_value = PropBoard(A, (), None, "Player props open 8 hours ...")
    inter = asker(cmd)
    await cmd.cog.props_command.callback(cmd.cog, inter, str(A))
    embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.fields == [] and embed.description == "Player props open 8 hours ..."
    unknown = asker(cmd)
    await cmd.cog.props_command.callback(cmd.cog, unknown, "nope")
    assert unknown.followup.send.await_args.args[0] == cog_mod.PICK_GAME


def test_props_player_filter_is_at_most_100_characters():
    """It is echoed in the answer when it matches nobody (Discord: 4096 a description)."""
    player = next(p for p in cog_mod.Parlays.props_command.parameters if p.name == "player")
    assert (player.min_value, player.max_value, player.required) == (1, 100, False)


async def test_game_and_player_autocomplete(cmd):
    with_props(cmd)
    games = await cmd.cog.game_autocomplete(None, "wild")
    assert [(c.name[:9], c.value) for c in games] == [("COL @ MIN", str(B))]
    inter = SimpleNamespace(namespace=SimpleNamespace(game=str(A)))
    players = await cmd.cog.player_autocomplete(cast(Any, inter), "aus")
    assert [c.value for c in players] == ["Auston Matthews"]
    nothing = SimpleNamespace(namespace=SimpleNamespace(game=None))
    assert await cmd.cog.player_autocomplete(cast(Any, nothing), "") == []


# a prop leg on a recorded game: 2026020595 TOR 3 @ DET 6 (Matthews: 1 goal, 1 assist)
REAL = 2026020595


def real_prop(selection: Selection) -> Leg:
    return Leg(REAL, "TOR", "DET", START, selection, 1950, "dk", START, "the-odds-api", "ev")


async def test_a_prop_grades_once_the_game_is_official(env, db, nhl_fixture):
    points = Selection("points", "over", 1.5, MATTHEWS, "Auston Matthews")
    placed = await bet(db, real_prop(points), stake=10)
    landing = nhl_fixture("landing_props_reg")
    env.results[REAL] = {**landing, "gameState": "FINAL"}
    env.bot.nhl.boxscore = AsyncMock(return_value=nhl_fixture("boxscore_props_reg"))
    await env.cog.sweep(NOW)  # final, not yet official: the prop waits
    still = await parlays.get(db, placed.id)
    assert still and still.status == OPEN and still.legs[0].grade is None
    env.bot.nhl.boxscore.assert_not_awaited()
    env.results[REAL] = landing  # OFF
    await env.cog.sweep(NOW)
    won = await parlays.get(db, placed.id)
    assert won and (won.status, won.payout, won.legs[0].grade) == (WON, 19, WON)
    env.bot.nhl.boxscore.assert_awaited_once_with(REAL)


async def test_a_prop_waits_while_the_boxscore_is_unreadable_then_voids(env, db, nhl_fixture):
    points = Selection("points", "over", 1.5, MATTHEWS, "Auston Matthews")
    placed = await bet(db, real_prop(points), stake=10)
    env.results[REAL] = nhl_fixture("landing_props_reg")
    env.bot.nhl.boxscore = AsyncMock(return_value={"id": REAL, "gameState": "OFF"})
    await env.cog.sweep(NOW)
    still = await parlays.get(db, placed.id)
    assert still and still.status == OPEN
    late = START + timedelta(hours=Config().parlays.void_after_hours)
    await env.cog.sweep(late)
    voided = await parlays.get(db, placed.id)
    assert voided and (voided.status, voided.payout) == (VOID, 10)
    [void] = journaled(env, "parlay_leg_void")
    assert void["reason"] == "the player stats were unavailable"


async def test_a_prop_waits_out_a_failed_boxscore_fetch_however_late(env, db, nhl_fixture):
    """Past void_after_hours (betting was off), a boxscore that can't be fetched
    leaves the prop to the next sweep, while the game's other legs are graded;
    a 404 (the NHL has no boxscore) voids it."""
    points = Selection("points", "over", 1.5, MATTHEWS, "Auston Matthews")
    team = Selection(MONEYLINE, "DET")
    placed = await bet(db, real_prop(points), stake=10)
    single = await bet(db, real_prop(team), stake=10, user_id=2)
    env.results[REAL] = nhl_fixture("landing_props_reg")
    late = START + timedelta(hours=Config().parlays.void_after_hours + 1)
    for failure in (
        httpx.ConnectError("down"),
        httpx.HTTPStatusError(
            "busy", request=httpx.Request("GET", "x"), response=httpx.Response(429)
        ),
    ):
        env.bot.nhl.boxscore = AsyncMock(side_effect=failure)
        await env.cog.sweep(late)
        still = await parlays.get(db, placed.id)
        assert still and still.status == OPEN and still.legs[0].grade is None
    won = await parlays.get(db, single.id)
    assert won and won.status == WON  # DET won 6-3: the game leg doesn't wait
    assert journaled(env, "parlay_leg_void") == []
    env.bot.nhl.boxscore = AsyncMock(return_value=nhl_fixture("boxscore_props_reg"))
    await env.cog.sweep(late)
    graded = await parlays.get(db, placed.id)  # Matthews had 2 points: over 1.5 wins
    assert graded and (graded.status, graded.legs[0].grade) == (WON, WON)
    gone = await bet(db, real_prop(points), stake=10, user_id=3)
    env.bot.nhl.boxscore = AsyncMock(
        side_effect=httpx.HTTPStatusError(
            "gone", request=httpx.Request("GET", "x"), response=httpx.Response(404)
        )
    )
    await env.cog.sweep(late)
    voided = await parlays.get(db, gone.id)
    assert voided and (voided.status, voided.payout) == (VOID, 10)


async def test_a_prop_waits_for_the_boxscore_to_be_official_too(env, db, nhl_fixture):
    points = Selection("points", "over", 1.5, MATTHEWS, "Auston Matthews")
    placed = await bet(db, real_prop(points), stake=10)
    env.results[REAL] = nhl_fixture("landing_props_reg")  # OFF
    boxscore = nhl_fixture("boxscore_props_reg")
    env.bot.nhl.boxscore = AsyncMock(return_value={**boxscore, "gameState": "FINAL"})
    await env.cog.sweep(NOW)
    still = await parlays.get(db, placed.id)
    assert still and still.status == OPEN and still.legs[0].grade is None
    env.bot.nhl.boxscore = AsyncMock(return_value=boxscore)
    await env.cog.sweep(NOW)
    won = await parlays.get(db, placed.id)
    assert won and won.status == WON


async def test_a_player_who_did_not_play_voids_his_leg(env, db, nhl_fixture):
    scratched = Selection("anytime_goal", "yes", None, 8470000, "Somebody Scratched")
    goal = Selection("anytime_goal", "yes", None, MATTHEWS, "Auston Matthews")
    other = leg(B, Selection(MONEYLINE, "COL"))
    placed = await bet(db, real_prop(scratched), stake=10)
    parlay = await bet(db, real_prop(goal), other, stake=10)
    env.results[REAL] = nhl_fixture("landing_props_reg")
    env.results[B] = landing(B, 3, 2)
    env.bot.nhl.boxscore = AsyncMock(return_value=nhl_fixture("boxscore_props_reg"))
    await env.cog.sweep(NOW)
    refunded = await parlays.get(db, placed.id)
    assert refunded and (refunded.status, refunded.payout) == (VOID, 10)
    won = await parlays.get(db, parlay.id)
    assert won and (won.status, won.payout) == (WON, 39)  # 10 x 1.95 x 2.0


# ---- /parlay bet: the bet slip panel (vezina-90e) ------------------------------


async def open_panel(cmd, user_id: int = 1):
    """/parlay bet; returns (its interaction, the panel or None)."""
    inter = asker(cmd, user_id)
    await cmd.cog.bet_command.callback(cmd.cog, inter)
    call = inter.followup.send.await_args
    assert call.kwargs["ephemeral"] is True  # only the member sees it
    return inter, call.kwargs.get("view")


def menu(panel) -> discord.ui.Select:
    [found] = [item for item in panel.children if isinstance(item, discord.ui.Select)]
    return found


def buttons(panel) -> dict[str | None, bool]:
    """{label: enabled} of the panel's buttons."""
    return {b.label: not b.disabled for b in panel.children if isinstance(b, discord.ui.Button)}


async def press(panel, label: str, user_id: int = 1):
    """Click the panel's `label` button as Discord dispatches it (the check first)."""
    [button] = [b for b in panel.children if isinstance(b, discord.ui.Button) and b.label == label]
    inter = fake_interaction(user=user(user_id))
    if await panel.interaction_check(inter):
        await button.callback(inter)
    return inter


async def pick(panel, value: str, user_id: int = 1):
    """Pick `value` in the panel's menu."""
    found = menu(panel)
    assert value in [o.value for o in found.options], value
    found._values = [value]
    inter = fake_interaction(user=user(user_id))
    if await panel.interaction_check(inter):
        await found.callback(inter)
    return inter


async def place_from(panel, stake: str = "40", public: bool = False):
    """Place, then send its form; returns (the form, the sending's interaction)."""
    clicked = await press(panel, "Place")
    form = clicked.response.send_modal.await_args.args[0]
    form.stake._value = stake
    form.audience._values = [cog_mod.PUBLIC_BET if public else cog_mod.PRIVATE_BET]
    sent = fake_interaction(user=user())
    await form.on_submit(sent)
    return form, sent


MARKET_OF = {"ml": MONEYLINE, "pl": PUCKLINE, "tot": TOTAL}


async def with_legs(cmd, *keys: str):
    """An onboarded member's panel with `keys` (offer keys) on the slip."""
    await onboard(cmd.db)
    inter, panel = await open_panel(cmd)
    for n, key in enumerate(keys):
        if n:
            await press(panel, "Add leg")
        game_id, code = key.split(":")[:2]
        await pick(panel, game_id)
        await pick(panel, MARKET_OF[code])
        await pick(panel, key)
    return inter, panel


def description(inter) -> str:
    return edited(inter)["embed"].description


def test_bet_is_paced():
    assert len(cog_mod.Parlays.bet_command.checks) == 1  # @per_member(): opening fetches odds


async def test_bet_needs_onboarding_and_something_to_bet_on(cmd):
    inter, panel = await open_panel(cmd)
    assert panel is None and "Finish onboarding" in inter.followup.send.await_args.args[0]
    await onboard(cmd.db)
    unavailable = "Odds are unavailable right now."
    cmd.odds.fresh_quotes.return_value = OddsBoard((), None, False, unavailable)
    inter, panel = await open_panel(cmd)
    assert panel is None
    assert inter.followup.send.await_args.args[0] == f"{cog_mod.NOTHING_TO_BET} {unavailable}"


async def test_bet_opens_the_members_own_slip_on_the_game_menu_for_14_minutes(cmd):
    await onboard(cmd.db)
    inter, panel = await open_panel(cmd)
    assert isinstance(panel, cog_mod.BetPanel)
    assert inter.response.deferred == [{"ephemeral": True, "thinking": True}]
    cmd.odds.fresh_quotes.assert_awaited_once()  # stale odds are refreshed first, if allowed
    embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.title == "Your bet slip" and "No legs yet." in embed.description
    assert menu(panel).placeholder == "Pick a game"
    assert [o.label[:9] for o in menu(panel).options] == ["BOS @ TOR", "COL @ MIN"]
    assert buttons(panel) == {"Back to slip": True}
    assert 13 * 60 < (panel.timeout or 0) <= 14 * 60  # from the command, however busy
    other = await press(panel, "Back to slip", user_id=2)
    assert other.sent == [(cog_mod.PANEL_NOT_YOURS, {"ephemeral": True})]
    other.edit_original_response.assert_not_awaited()
    await panel.on_timeout()
    closed = edited(inter)  # through the command's own token
    assert closed["content"] == cog_mod.PANEL_EXPIRED and closed["view"] is panel
    assert all(getattr(item, "disabled", False) for item in panel.children)
    late = await press(panel, "Back to slip")
    late.edit_original_response.assert_not_awaited()  # closed: nothing changes


async def test_a_form_sent_once_the_slip_closed_places_nothing(cmd):
    _, panel = await with_legs(cmd, TOR_ML)
    clicked = await press(panel, "Place")
    form = clicked.response.send_modal.await_args.args[0]
    assert (form.timeout or 0) > (panel.timeout or 0) + 50  # it outlives the panel, to say so
    await panel.on_timeout()
    form.stake._value = "10"
    form.audience._values = [cog_mod.PRIVATE_BET]
    sent = fake_interaction(user=user())
    await form.on_submit(sent)
    assert sent.sent == [(cog_mod.PANEL_CLOSED, {"ephemeral": True})]
    assert await parlays.open_for(cmd.db, 1) == []


async def test_a_leg_is_a_game_a_bet_type_and_a_side_then_its_game_leaves_the_menu(cmd):
    await onboard(cmd.db)
    _, panel = await open_panel(cmd)
    clicked = await pick(panel, str(A))
    assert clicked.response.deferred == [{}] and edited(clicked)["view"] is panel
    assert [o.label for o in menu(panel).options] == ["Winner", "Total goals"]  # no props here
    assert buttons(panel) == {"Back": True, "Back to slip": True}
    await pick(panel, MONEYLINE)
    assert [o.label for o in menu(panel).options] == [
        "BOS moneyline +130 (2.30)",
        "TOR moneyline -150 (1.666)",
    ]
    added = await pick(panel, TOR_ML)
    embed = edited(added)["embed"]
    assert embed.title == "Your bet slip: single"
    assert "1. BOS @ TOR" in embed.description
    assert "**TOR moneyline** -150 (1.666)" in embed.description
    assert {f.name: f.value for f in embed.fields} == {"Odds": "-150 (1.666)"}
    assert buttons(panel) == {"Add leg": True, "Remove leg": True, "Clear": True, "Place": True}
    await press(panel, "Add leg")
    assert [o.value for o in menu(panel).options] == [str(B)]  # one leg per game
    await press(panel, "Back to slip")
    assert "Add leg" in buttons(panel)


async def test_placing_from_the_panel_debits_and_records_the_bet(cmd):
    _, panel = await with_legs(cmd, TOR_ML)
    form, sent = await place_from(panel, "40")
    assert form.title == "Place your single"
    assert form.children[0].description == "You have 100 points. A win pays 1.666 times the stake."
    [placed] = await parlays.open_for(cmd.db, 1)
    assert (placed.kind, placed.stake, placed.legs[0].leg.odds_milli) == ("Single", 40, 1666)
    assert placed.legs[0].leg.start == cmd.start  # the NHL's start
    assert await cash(cmd.db) == market.STARTING - 40
    receipt = edited(sent)
    assert receipt["content"] == f"Placed: single #{placed.id}."
    assert receipt["embed"].title == f"Single #{placed.id}" and receipt["view"] is None
    assert placed.message is None and cmd.channel.sent == []  # private: no post
    [entry] = journaled(cmd, "parlay_placed")
    assert (entry["parlay_id"], entry["public"]) == (placed.id, False)
    assert panel.finished and panel.is_finished()


async def test_a_public_bet_from_the_panel_posts_its_slip_without_pings(cmd):
    _, panel = await with_legs(cmd, TOR_ML, COL_ML)
    _, sent = await place_from(panel, "10", public=True)
    [placed] = await parlays.open_for(cmd.db, 1)
    assert placed.kind == "2-leg parlay" and placed.potential_payout == 29
    [message] = cmd.channel.messages.values()  # FakeChannel(no_pings=True) checked the send
    assert message.embed.title == f"2-leg parlay #{placed.id}"
    assert placed.message == f"77:{message.id}"  # edited as it settles
    assert "posted in this channel" in edited(sent)["content"]
    assert journaled(cmd, "parlay_placed")[0]["public"] is True


async def test_moved_odds_place_nothing_and_show_the_slip_repriced(cmd):
    cmd.cog.placing = Cooldown(timedelta(seconds=15))  # given back: placing again works at once
    _, panel = await with_legs(cmd, TOR_ML)
    cmd.odds.fresh_quotes.return_value = cmd.board(tor_odds=1600)
    _, sent = await place_from(panel, "40", public=True)
    assert await parlays.open_for(cmd.db, 1) == [] and not panel.finished
    embed = edited(sent)["embed"]
    assert embed.description.startswith(f"**{cog_mod.ODDS_MOVED}**")
    assert "**TOR moneyline** -167 (1.60)" in embed.description
    fields = {f.name: f.value for f in embed.fields}
    assert (fields["Stake"], fields["Pays if it wins"]) == ("40 points", "64 points")
    form, sent = await place_from(panel, "40", public=True)
    assert form.stake.default == "40"  # the stake and audience entered before
    assert [o.default for o in form.audience.options] == [False, True]
    [placed] = await parlays.open_for(cmd.db, 1)
    assert placed.legs[0].leg.odds_milli == 1600


async def test_a_game_that_starts_meanwhile_comes_off_the_slip(cmd):
    _, panel = await with_legs(cmd, TOR_ML, COL_ML)
    cmd.schedule[1] = ScheduledGame(B, "COL", "MIN", cmd.start, "LIVE")  # dropped early
    _, sent = await place_from(panel, "10")
    assert await parlays.open_for(cmd.db, 1) == []
    assert description(sent).splitlines()[:2] == [
        f"**{cog_mod.NOTHING_PLACED}**",
        "**COL @ MIN: COL moneyline is off your slip: its game has started (bets close at "
        "puck drop).**",
    ]
    await place_from(panel, "10")  # the rest, as it stands now
    [placed] = await parlays.open_for(cmd.db, 1)
    assert placed.kind == "Single" and placed.legs[0].leg.game_id == A


async def test_a_leg_comes_off_at_puck_drop_with_the_next_click(cmd, monkeypatch):
    _, panel = await with_legs(cmd, TOR_ML)
    monkeypatch.setattr(cog_mod, "datetime", frozen_datetime(cmd.start + timedelta(minutes=1)))
    clicked = await press(panel, "Add leg")
    text = description(clicked)
    assert "**BOS @ TOR: TOR moneyline is off your slip: its game has started.**" in text
    assert "No legs yet." in text and "No other game has odds right now." in text
    assert buttons(panel)["Add leg"] and not buttons(panel)["Place"]


async def test_a_moved_line_takes_its_leg_off(cmd):
    _, panel = await with_legs(cmd, f"{A}:tot:over:6.5")
    board = cmd.board()
    moved = tuple(
        replace(q, price=replace(q.price, point=5.5)) if q.price.market == TOTAL else q
        for q in board.quotes
    )
    cmd.odds.fresh_quotes.return_value = replace(board, quotes=moved)
    _, sent = await place_from(panel, "10")
    assert await parlays.open_for(cmd.db, 1) == []
    text = description(sent)
    assert "BOS @ TOR: Over 6.5 is off your slip: it isn't on offer any more" in text
    assert "No legs yet." in text


async def test_player_bets_are_a_team_then_a_player_then_a_bet(cmd):
    await onboard(cmd.db)
    with_props(cmd)
    cmd.odds.game_players.return_value = [Player(MATTHEWS, "Auston", "Matthews", "TOR", "C", 34)]
    _, panel = await open_panel(cmd)
    await pick(panel, PARLAY)  # player bets offered: the parlay type first
    await pick(panel, str(A))
    assert [o.label for o in menu(panel).options] == ["Winner", "Total goals", "Player bets"]
    cmd.odds.fresh_props.assert_not_awaited()  # fetched once Player bets are picked
    await pick(panel, PROPS)
    [game, _] = cmd.odds.fresh_props.await_args.args
    assert game == NHLGame(A, "BOS", "TOR", cmd.start)  # as /parlay props fetches them
    assert [o.label for o in menu(panel).options] == ["TOR: Toronto Maple Leafs"]
    await pick(panel, "TOR:0")
    assert [o.label for o in menu(panel).options] == ["Auston Matthews"]
    await pick(panel, str(MATTHEWS))
    assert [o.label for o in menu(panel).options] == [
        "Over 1.5 points -105 (1.95)",
        "Under 1.5 points -115 (1.87)",
    ]
    await pick(panel, MATTHEWS_OVER)
    await place_from(panel, "20")
    [placed] = await parlays.open_for(cmd.db, 1)
    assert placed.legs[0].leg.selection == Selection("points", "over", 1.5, MATTHEWS)
    assert placed.potential_payout == 39


async def with_prop_leg(cmd):
    """An onboarded member's panel with Auston Matthews over 1.5 points on the slip."""
    await onboard(cmd.db)
    with_props(cmd)
    cmd.odds.game_players.return_value = [Player(MATTHEWS, "Auston", "Matthews", "TOR", "C", 34)]
    _, panel = await open_panel(cmd)
    for value in (PARLAY, str(A), PROPS, "TOR:0", str(MATTHEWS), MATTHEWS_OVER):
        await pick(panel, value)
    return panel


async def test_a_prop_leg_is_priced_again_from_its_games_props_alone(cmd):
    panel = await with_prop_leg(cmd)
    lines, props = cmd.odds.fresh_quotes.await_count, cmd.odds.fresh_props.await_count
    await place_from(panel, "20")
    assert cmd.odds.fresh_quotes.await_count == lines  # no game market picked: no lines refresh
    assert cmd.odds.fresh_props.await_count == props + 1
    [placed] = await parlays.open_for(cmd.db, 1)
    assert placed.legs[0].leg.selection.player == "Auston Matthews"
    row = await cmd.db.fetchone("SELECT market, side, point, player_id, player FROM parlay_legs")
    assert dict(row) == {
        "market": "points",
        "side": "over",
        "point": 1.5,
        "player_id": MATTHEWS,
        "player": "Auston Matthews",
    }


async def test_a_prop_no_longer_offered_says_why(cmd):
    panel = await with_prop_leg(cmd)
    stale = "Today's player props budget is spent; try again tomorrow."
    cmd.odds.fresh_props.return_value = PropBoard(A, (), None, stale)
    _, sent = await place_from(panel, "10")
    text = description(sent)
    assert text.startswith("**Not placed: Leg 1 isn't on offer any more") and stale in text
    assert await parlays.open_for(cmd.db, 1) == [] and len(panel.state.legs) == 1


async def test_a_moved_prop_price_shows_the_slip_repriced(cmd):
    panel = await with_prop_leg(cmd)
    with_props(cmd, over=2100)
    _, sent = await place_from(panel, "10")
    assert description(sent).startswith(f"**{cog_mod.ODDS_MOVED}**")
    assert await parlays.open_for(cmd.db, 1) == []


async def test_player_bets_say_why_there_are_none(cmd, caplog):
    await onboard(cmd.db)
    with_props(cmd)
    not_yet = "Player props open 8 hours before puck drop."
    cmd.odds.fresh_props.return_value = PropBoard(A, (), None, not_yet)
    _, panel = await open_panel(cmd)
    await pick(panel, PARLAY)
    await pick(panel, str(A))
    refused = await pick(panel, PROPS)
    assert description(refused).startswith(f"**{not_yet}**")
    assert menu(panel).placeholder == "Pick a bet type"  # back on the bet types
    cmd.odds.fresh_props.side_effect = RuntimeError("bug")
    with caplog.at_level("ERROR"):
        failed = await pick(panel, PROPS)
    assert description(failed).startswith(f"**{PROPS_UNAVAILABLE}**")
    assert "player props of game" in caplog.text


async def test_legs_come_off_with_remove_leg_or_clear(cmd):
    _, panel = await with_legs(cmd, TOR_ML, COL_ML)
    await press(panel, "Remove leg")
    assert [o.label for o in menu(panel).options] == [
        "1. BOS @ TOR: TOR moneyline",
        "2. COL @ MIN: COL moneyline",
    ]
    removed = await pick(panel, "0")
    assert "**Taken off: BOS @ TOR: TOR moneyline.**" in description(removed)
    assert panel.state.picks() == [(B, Selection(MONEYLINE, "COL"))]
    await press(panel, "Clear")
    assert panel.state.legs == []
    assert buttons(panel) == {"Add leg": True, "Remove leg": False, "Clear": False, "Place": False}


async def test_a_stake_the_rules_refuse_places_nothing_and_the_slip_stays(cmd):
    cmd.bot.config = Config(parlays=ParlaysConfig(max_stake=50))
    _, panel = await with_legs(cmd, TOR_ML)
    for stake, why in (
        ("lots", cog_mod.BAD_STAKE),
        ("60", "Not placed: The most you can stake is 50 points."),
    ):
        _, sent = await place_from(panel, stake)
        assert description(sent).startswith(f"**{why}**"), stake
    cmd.bot.config = Config()
    _, sent = await place_from(panel, str(market.STARTING + 1))
    assert f"You have {market.STARTING} points in cash" in description(sent)
    assert await parlays.open_for(cmd.db, 1) == [] and not panel.finished


async def test_one_placing_cooldown_per_member_across_their_slips(cmd):
    cmd.cog.placing = Cooldown(timedelta(seconds=15))
    _, panel = await with_legs(cmd, TOR_ML)
    _, other = await open_panel(cmd)  # a second slip, say on another device
    for value in (str(B), MONEYLINE, COL_ML):
        await pick(other, value)
    await place_from(panel, "10")  # placed: the cooldown is charged
    _, sent = await place_from(other, "10")
    assert description(sent).startswith("**Slow down: you can use that again in")
    assert len(await parlays.open_for(cmd.db, 1)) == 1 and not other.finished


async def test_placing_checks_onboarding_again(cmd):
    """A member sent back to onboarding with a slip open places nothing."""
    _, panel = await with_legs(cmd, TOR_ML)
    await cmd.db.execute("UPDATE user_profile SET onboarded_at = NULL WHERE user_id = 1")
    _, sent = await place_from(panel, "10")
    assert description(sent).startswith("**Finish onboarding")
    assert await parlays.open_for(cmd.db, 1) == [] and not panel.finished


async def test_two_forms_sent_at_once_place_once(cmd):
    _, panel = await with_legs(cmd, TOR_ML)
    forms = [(await press(panel, "Place")).response.send_modal.await_args.args[0] for _ in "ab"]
    sent = [fake_interaction(user=user()) for _ in forms]
    for form in forms:
        form.stake._value = "40"
        form.audience._values = [cog_mod.PRIVATE_BET]
    await asyncio.gather(*(f.on_submit(s) for f, s in zip(forms, sent, strict=True)))
    assert len(await parlays.open_for(cmd.db, 1)) == 1
    assert await cash(cmd.db) == market.STARTING - 40  # debited once
    assert len(journaled(cmd, "parlay_placed")) == 1
    assert sent[1].sent == [(cog_mod.PANEL_CLOSED, {"ephemeral": True})]


async def test_a_failing_click_is_logged_and_the_member_told(cmd, caplog):
    _, panel = await with_legs(cmd, TOR_ML)
    cmd.odds.fresh_quotes.side_effect = RuntimeError("bug")
    [add] = [b for b in panel.children if isinstance(b, discord.ui.Button) and b.label == "Add leg"]
    inter = fake_interaction(user=user())
    with pytest.raises(RuntimeError):
        await add.callback(inter)
    assert not panel.lock.locked()
    with caplog.at_level("ERROR"):
        await panel.on_error(inter, RuntimeError("bug"), add)  # discord.py hands it over
    assert "the bet slip panel of 1 failed" in caplog.text
    assert inter.sent == [(cog_mod.PANEL_FAILED, {"ephemeral": True})]


async def test_a_failure_once_the_bet_is_stored_never_places_it_twice(cmd):
    _, panel = await with_legs(cmd, TOR_ML)
    second = (await press(panel, "Place")).response.send_modal.await_args.args[0]
    cmd.bot.journal.write.side_effect = RuntimeError("disk full")  # after store.place
    with pytest.raises(RuntimeError):
        await place_from(panel, "10")
    assert len(await parlays.open_for(cmd.db, 1)) == 1
    second.stake._value = "10"
    second.audience._values = [cog_mod.PRIVATE_BET]
    sent = fake_interaction(user=user())
    await second.on_submit(sent)  # a form opened before, or the same one again
    assert sent.sent == [(cog_mod.PANEL_CLOSED, {"ephemeral": True})]
    again = await press(panel, "Place")
    assert again.sent == [(cog_mod.PANEL_CLOSED, {"ephemeral": True})]
    assert len(await parlays.open_for(cmd.db, 1)) == 1


async def test_a_slip_that_fails_to_post_still_says_the_bet_is_placed(cmd, caplog, monkeypatch):
    _, panel = await with_legs(cmd, TOR_ML)
    cmd.channel.send = AsyncMock(side_effect=aiohttp.ClientOSError("connection reset"))
    with caplog.at_level("ERROR"):
        _, sent = await place_from(panel, "10", public=True)
    [placed] = await parlays.open_for(cmd.db, 1)
    assert edited(sent)["content"] == (
        f"Placed: single #{placed.id}. It couldn't be posted here, so only you see it."
    )
    assert f"posting the slip of bet {placed.id} failed" in caplog.text
    assert placed.message is None and panel.finished
    _, panel = await with_legs(cmd, COL_ML)
    del cmd.channel.send  # the channel's own send again
    monkeypatch.setattr(parlays, "set_message", AsyncMock(side_effect=RuntimeError("locked")))
    with caplog.at_level("ERROR"):
        _, sent = await place_from(panel, "10", public=True)
    [_, posted] = await parlays.open_for(cmd.db, 1)
    assert edited(sent)["content"] == (
        f"Placed: single #{posted.id}. Its slip is posted in this channel, but it won't show "
        "the result."
    )
    assert f"recording the posted slip of bet {posted.id} failed" in caplog.text


async def test_a_form_opened_on_older_odds_places_nothing(cmd):
    cmd.cog.placing = Cooldown(timedelta(seconds=15))
    _, panel = await with_legs(cmd, TOR_ML)
    first = (await press(panel, "Place")).response.send_modal.await_args.args[0]
    second = (await press(panel, "Place")).response.send_modal.await_args.args[0]
    cmd.odds.fresh_quotes.return_value = cmd.board(tor_odds=1600)
    for form in (first, second):  # the first re-prices the slip behind the second
        form.stake._value = "40"
        form.audience._values = [cog_mod.PRIVATE_BET]
        sent = fake_interaction(user=user())
        await form.on_submit(sent)
        assert description(sent).startswith(f"**{cog_mod.ODDS_MOVED}**")
    assert await parlays.open_for(cmd.db, 1) == [] and not panel.finished
    await place_from(panel, "40")  # agreed to the new price: no cooldown charged meanwhile
    [placed] = await parlays.open_for(cmd.db, 1)
    assert placed.legs[0].leg.odds_milli == 1600


async def test_a_form_opened_on_other_legs_places_nothing(cmd):
    _, panel = await with_legs(cmd, TOR_ML, COL_ML)
    form = (await press(panel, "Place")).response.send_modal.await_args.args[0]
    await press(panel, "Remove leg")  # another device
    await pick(panel, "0")
    form.stake._value = "10"
    form.audience._values = [cog_mod.PRIVATE_BET]
    sent = fake_interaction(user=user())
    await form.on_submit(sent)
    assert description(sent).startswith(f"**{cog_mod.SLIP_CHANGED}**")
    assert await parlays.open_for(cmd.db, 1) == []


async def test_a_stake_the_rules_refuse_gives_the_placing_cooldown_back(cmd):
    cmd.cog.placing = Cooldown(timedelta(seconds=15))
    cmd.bot.config = Config(parlays=ParlaysConfig(max_stake=50))
    _, panel = await with_legs(cmd, TOR_ML)
    _, sent = await place_from(panel, "60")
    assert description(sent).startswith("**Not placed: The most you can stake is 50 points.**")
    await place_from(panel, "50")  # corrected at once
    [placed] = await parlays.open_for(cmd.db, 1)
    assert placed.stake == 50


async def test_a_bet_store_place_refuses_gives_the_placing_cooldown_back(cmd, monkeypatch):
    cmd.cog.placing = Cooldown(timedelta(seconds=15))
    _, panel = await with_legs(cmd, TOR_ML)
    real_place = parlays.place
    monkeypatch.setattr(parlays, "place", AsyncMock(side_effect=parlays.BetError("Too many.")))
    _, sent = await place_from(panel, "10")
    assert description(sent).startswith("**Not placed: Too many.**") and not panel.finished
    monkeypatch.setattr(parlays, "place", real_place)
    await place_from(panel, "10")
    assert len(await parlays.open_for(cmd.db, 1)) == 1


async def test_odds_that_cant_be_refreshed_keep_the_slips_legs(cmd):
    _, panel = await with_legs(cmd, TOR_ML, COL_ML)
    unavailable = "Odds are unavailable right now."
    cmd.odds.fresh_quotes.return_value = OddsBoard((), None, False, unavailable)
    _, sent = await place_from(panel, "10")
    assert await parlays.open_for(cmd.db, 1) == []
    assert description(sent).startswith("**Not placed: Leg 1 isn't on offer any more")
    assert unavailable in description(sent)
    assert panel.state.picks() == [
        (A, Selection(MONEYLINE, "TOR")),
        (B, Selection(MONEYLINE, "COL")),
    ]


# ---- same game parlays (vezina-nna) -------------------------------------------


async def test_a_same_game_parlay_from_the_panel_stays_on_its_game_and_is_priced_trimmed(cmd):
    await onboard(cmd.db)
    with_props(cmd)  # Auston Matthews over 1.5 points at 1.95
    cmd.odds.game_players.return_value = [Player(MATTHEWS, "Auston", "Matthews", "TOR", "C", 34)]
    _, panel = await open_panel(cmd)
    assert menu(panel).placeholder == "Parlay or same game parlay?"
    assert [o.value for o in menu(panel).options] == [PARLAY, SAME_GAME]
    assert buttons(panel) == {"Back to slip": True}  # its first menu
    await pick(panel, SAME_GAME)
    assert buttons(panel) == {"Back": True, "Back to slip": True}
    await pick(panel, str(A))
    await pick(panel, MONEYLINE)
    one = await pick(panel, TOR_ML)
    assert edited(one)["embed"].title == "Your bet slip: single"  # one leg alone
    assert SAME_GAME_ONE_LEG in description(one)
    await press(panel, "Add leg")
    assert [o.label for o in menu(panel).options] == ["Player bets"]  # its game: no game menu
    assert buttons(panel) == {"Back to slip": True}
    for value in (PROPS, "TOR:0", str(MATTHEWS)):
        await pick(panel, value)
    two = await pick(panel, MATTHEWS_OVER)
    embed = edited(two)["embed"]
    assert embed.title == "Your bet slip: same game parlay"
    assert (
        "the legs' odds multiplied, 3.248, \N{MULTIPLICATION SIGN} 0.85 for each leg after the "
        "first = 2.761"
    ) in embed.description
    assert {f.name: f.value for f in embed.fields} == {"Odds": "+176 (2.761)"}
    form, sent = await place_from(panel, "50")
    assert form.title == "Place your same game parlay"
    assert form.children[0].description == "You have 100 points. A win pays 2.761 times the stake."
    [placed] = await parlays.open_for(cmd.db, 1)
    assert (placed.kind, placed.same_game_factor_milli, placed.max_payout) == (
        "Same game parlay",
        850,
        0,
    )
    assert placed.potential_payout == 138  # 50 x 1.666 x 1.95 x 0.85
    receipt = edited(sent)
    assert receipt["content"] == f"Placed: same game parlay #{placed.id}."
    assert receipt["embed"].title == f"Same game parlay #{placed.id}"
    assert receipt["embed"].footer.text.endswith("re-priced the same way, as DraftKings does.")
    [entry] = journaled(cmd, "parlay_placed")
    assert entry["same_game_factor_milli"] == 850


async def test_a_void_re_prices_a_same_game_parlay_with_the_factor_it_was_placed_with(cmd):
    owner = SimpleNamespace(send=AsyncMock())
    cmd.bot.get_user = lambda uid: owner
    nylander = Selection("anytime_goal", "yes", None, 8477939, "William Nylander")
    legs = (
        leg(A, Selection(MONEYLINE, "TOR"), 1666),
        leg(A, Selection("points", OVER, 1.5, MATTHEWS, "Auston Matthews"), 1950),
        leg(A, nylander, 2200),
    )
    await stocks.account(cmd.db, 1)
    placed = await parlays.place(cmd.db, 1, Slip(legs, 50, 900), max_open=10, at=START)
    await parlays.grade_leg(cmd.db, placed.id, 1, WON)
    await parlays.grade_leg(cmd.db, placed.id, 3, WON)
    mod = fake_interaction(user=fake_member(9), client=cmd.bot)
    await cmd.cog.void.callback(cmd.cog, mod, placed.id, "bad line", 2)  # the setting is 0.85
    after = await parlays.get(cmd.db, placed.id)
    assert after and (after.status, after.payout) == (WON, 164)  # 50 x 1.666 x 2.20 x 0.9
    text = owner.send.await_args.args[0]
    assert text == (
        f"A moderator voided leg 2 of your same game parlay #{placed.id} (bad line). "
        "Won: paid 164 points (+114)."
    )
    assert "as DraftKings does" in owner.send.await_args.kwargs["embed"].footer.text
