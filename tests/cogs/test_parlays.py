import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import httpx
import pytest

from tests.fakes import (
    FakeChannel,
    FakeMessage,
    fake_interaction,
    fake_member,
    invoke_checked,
    not_found,
)
from vezina.cogs import parlays as cog_mod
from vezina.config import MAX_LEGS, Config, ParlaysConfig
from vezina.nhl.models import ScheduledGame
from vezina.odds.cache import Event, Price, PropPrice, PropQuote, Quote
from vezina.odds.providers import NHLGame
from vezina.odds.service import OddsBoard, OddsStatus, PropBoard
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
from vezina.permissions import NOT_MODERATOR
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
    return fake_interaction(user=user(user_id, **kw), channel=cmd.channel, client=cmd.bot)


async def onboard(db, user_id: int = 1):
    await profiles.assume_defaults(db, user_id)
    await profiles.complete_onboarding(db, user_id)


TOR_ML = f"{A}:ml:TOR:"
COL_ML = f"{B}:ml:COL:"


async def preview(cmd, *legs: str, stake: int = 10, public: bool = False, user_id: int = 1):
    """/parlay place; returns (its interaction, the confirmation's view or None)."""
    inter = asker(cmd, user_id)
    options = {f"leg{n}": key for n, key in enumerate(legs, 1)}
    await cmd.cog.place.callback(cmd.cog, inter, stake, public=public, **options)
    call = inter.followup.send.await_args
    assert call.kwargs["ephemeral"] is True  # the confirmation is always private
    return inter, call.kwargs.get("view")


async def click(view, button: str = "confirm_button", user_id: int = 1):
    inter = fake_interaction(user=user(user_id))
    if await view.interaction_check(inter):
        await getattr(view, button).callback(inter)
    return inter


def edited(inter) -> dict:
    return inter.edit_original_response.await_args.kwargs


def test_place_has_a_leg_option_per_max_legs():
    params = [p.name for p in cog_mod.Parlays.place.parameters]
    assert [p for p in params if p.startswith("leg")] == [f"leg{n}" for n in range(1, MAX_LEGS + 1)]
    assert len(params) <= 25  # Discord's limit on a command's options


async def test_autocomplete_lists_cached_bets_within_discords_limits(cmd):
    found = await cmd.cog.leg_autocomplete(None, "wild")
    assert [c.value for c in found] == [COL_ML, f"{B}:ml:MIN:"]
    assert found[0].name.startswith("COL @ MIN") and "COL moneyline -125 (1.80)" in found[0].name
    many = [q for _ in range(10) for q in cmd.board().quotes]  # duplicates: one per pick
    cmd.odds.quotes.return_value = many
    everything = await cmd.cog.leg_autocomplete(None, "")
    assert len(everything) == 6 and len(everything) <= 25
    assert all(len(c.name) <= 100 and len(c.value) <= 100 for c in everything)
    cmd.odds.fresh_quotes.assert_not_awaited()  # never a call to the odds source


async def test_autocomplete_refreshes_stale_odds_in_the_background(cmd):
    cmd.odds.is_fresh.return_value = False
    cmd.odds.quotes.return_value = []  # stale prices aren't offered
    assert await cmd.cog.leg_autocomplete(None, "tor") == []
    await cmd.cog.leg_autocomplete(None, "toro")  # one refresh at a time
    task = cmd.cog.background_refresh
    assert task is not None
    await task
    cmd.odds.fresh_quotes.assert_awaited_once_with()


async def test_autocomplete_lists_only_games_not_started(cmd):
    cmd.odds.quotes.return_value = []  # the cache serves only games ahead (cache.upcoming_quotes)
    assert await cmd.cog.leg_autocomplete(None, "") == []
    [asked_at] = cmd.odds.quotes.await_args.args  # the cache's games starting after then
    assert abs((asked_at - datetime.now(UTC)).total_seconds()) < 5


async def test_placing_needs_onboarding(cmd):
    inter, view = await preview(cmd, TOR_ML)
    assert view is None and "Finish onboarding" in inter.followup.send.await_args.args[0]


async def test_a_single_is_confirmed_then_debited(cmd):
    await onboard(cmd.db)
    inter, view = await preview(cmd, TOR_ML, stake=40)
    embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.title == "Confirm your single"
    fields = {f.name: f.value for f in embed.fields}
    assert fields == {"Stake": "40 points", "Odds": "-150 (1.666)", "Pays if it wins": "66 points"}
    assert "Odds age: 5 min" in embed.footer.text
    assert await cash(cmd.db) == market.STARTING  # nothing debited before Confirm
    done = await click(view)
    assert view.finished and view.is_finished()
    [placed] = await parlays.open_for(cmd.db, 1)
    assert (placed.kind, placed.stake, placed.legs[0].leg.odds_milli) == ("Single", 40, 1666)
    assert placed.legs[0].leg.start == cmd.start  # the NHL's start
    assert await cash(cmd.db) == market.STARTING - 40
    receipt = edited(done)
    assert receipt["view"] is None and receipt["embed"].title == f"Single #{placed.id}"
    assert placed.message is None and cmd.channel.sent == []  # private: no post
    assert journaled(cmd, "parlay_placed")[0]["parlay_id"] == placed.id
    await click(view)  # a second click places nothing more
    assert len(await parlays.open_for(cmd.db, 1)) == 1


async def test_a_parlay_of_several_legs(cmd):
    await onboard(cmd.db)
    inter, view = await preview(cmd, TOR_ML, COL_ML, stake=10)
    assert inter.followup.send.await_args.kwargs["embed"].title == "Confirm your 2-leg parlay"
    await click(view)
    [placed] = await parlays.open_for(cmd.db, 1)
    assert placed.kind == "2-leg parlay" and placed.potential_payout == 29  # 10 x 1.666 x 1.8
    assert await cash(cmd.db) == market.STARTING - 10


async def test_a_price_change_asks_again_before_placing(cmd):
    await onboard(cmd.db)
    _, view = await preview(cmd, TOR_ML, COL_ML)
    cmd.odds.fresh_quotes.return_value = cmd.board(tor_odds=1600)
    first = await click(view)
    shown = edited(first)
    assert shown["view"] is view and "odds changed" in shown["embed"].description
    assert await parlays.open_for(cmd.db, 1) == [] and not view.finished
    await click(view)  # confirmed at the new price
    [placed] = await parlays.open_for(cmd.db, 1)
    assert placed.legs[0].leg.odds_milli == 1600


async def test_a_moved_line_or_a_started_game_is_refused(cmd):
    await onboard(cmd.db)
    inter, view = await preview(cmd, f"{A}:tot:over:5.5")  # not the line on offer
    assert view is None and "isn't on offer" in inter.followup.send.await_args.args[0]
    cmd.schedule[0] = ScheduledGame(A, "BOS", "TOR", cmd.start, "LIVE")  # dropped early
    inter, view = await preview(cmd, TOR_ML)
    assert view is None and "already started" in inter.followup.send.await_args.args[0]
    inter, view = await preview(cmd, "TOR moneyline")  # typed, not picked
    assert view is None and "pick a bet from the list" in inter.followup.send.await_args.args[0]
    for forged in ("²:ml:TOR:", f"{A}:pl:TOR:²", f"{A}:tot:over:inf"):
        inter, view = await preview(cmd, forged)  # not a key: refused, no exception
        assert view is None and "pick a bet" in inter.followup.send.await_args.args[0], forged


async def test_a_game_starting_between_preview_and_confirm_is_refused(cmd):
    await onboard(cmd.db)
    _, view = await preview(cmd, TOR_ML, COL_ML)
    cmd.schedule[1] = ScheduledGame(B, "COL", "MIN", cmd.start, "LIVE")
    done = await click(view)
    assert "already started" in edited(done)["content"] and view.finished
    assert await parlays.open_for(cmd.db, 1) == [] and await cash(cmd.db) == market.STARTING


async def test_cancel_and_timeout_place_nothing(cmd):
    await onboard(cmd.db)
    _, view = await preview(cmd, TOR_ML)
    cancelled = await click(view, "cancel_button")
    shown = edited(cancelled)
    assert (shown["content"], shown["view"]) == ("Cancelled: nothing was placed.", None)
    await click(view)  # too late
    inter, view = await preview(cmd, TOR_ML)
    await view.on_timeout()
    expired = edited(inter)
    assert expired["content"] == "Expired: nothing was placed."
    assert all(item.disabled for item in view.children)
    await click(view)
    assert await parlays.open_for(cmd.db, 1) == [] and await cash(cmd.db) == market.STARTING


async def test_a_double_confirm_places_once(cmd):
    await onboard(cmd.db)
    _, view = await preview(cmd, TOR_ML, stake=40)
    await asyncio.gather(click(view), click(view))  # two Confirms at once
    assert len(await parlays.open_for(cmd.db, 1)) == 1
    assert await cash(cmd.db) == market.STARTING - 40  # debited once
    assert len(journaled(cmd, "parlay_placed")) == 1


async def test_cancel_during_a_slow_confirm_answers_at_once(cmd):
    await onboard(cmd.db)
    _, view = await preview(cmd, TOR_ML)
    release = asyncio.Event()
    board = cmd.board()

    async def slow_refresh(_now):
        await release.wait()
        return board

    cmd.odds.fresh_quotes.side_effect = slow_refresh
    confirming = asyncio.create_task(click(view))
    await asyncio.sleep(0)  # Confirm now holds the lock, waiting on the odds
    assert view.lock.locked()
    cancel = fake_interaction(user=user())
    cancelling = asyncio.create_task(view.cancel_button.callback(cancel))
    await asyncio.sleep(0)
    cancel.response.defer.assert_awaited_once()  # answered within Discord's 3 seconds
    assert not cancelling.done()  # while still waiting on the lock
    release.set()
    await asyncio.gather(confirming, cancelling)
    cancel.edit_original_response.assert_not_awaited()  # Confirm placed it first
    assert len(await parlays.open_for(cmd.db, 1)) == 1


async def test_only_the_author_can_confirm(cmd):
    await onboard(cmd.db)
    _, view = await preview(cmd, TOR_ML)
    other = await click(view, user_id=2)
    assert other.sent == [
        ("Only the member who made this slip can confirm it.", {"ephemeral": True})
    ]
    assert await parlays.open_for(cmd.db, 1) == []


async def test_a_public_bet_posts_its_slip_without_pings(cmd):
    await onboard(cmd.db)
    _, view = await preview(cmd, TOR_ML, public=True)
    done = await click(view)
    [placed] = await parlays.open_for(cmd.db, 1)
    [message] = cmd.channel.messages.values()  # FakeChannel(no_pings=True) checked the send
    assert message.embed.title == f"Single #{placed.id}"
    assert placed.message == f"77:{message.id}"  # edited as it settles
    assert "posted in this channel" in edited(done)["content"]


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
MATTHEWS_UNDER = f"{A}:pts:{MATTHEWS}:under:1.5"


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


async def test_leg_autocomplete_lists_props_named_not_a_teams_many(cmd):
    with_props(cmd)
    named = await cmd.cog.leg_autocomplete(None, "matthews")
    assert [c.value for c in named] == [MATTHEWS_OVER, MATTHEWS_UNDER]
    assert "Auston Matthews Over 1.5 points -105 (1.95)" in named[0].name
    assert [c.value for c in await cmd.cog.leg_autocomplete(None, "matth over")] == [MATTHEWS_OVER]
    team = await cmd.cog.leg_autocomplete(None, "tor")
    assert all(":pts:" not in c.value for c in team) and team  # the game's markets only
    assert [c.value for c in await cmd.cog.leg_autocomplete(None, "leafs points")] == [
        MATTHEWS_OVER,
        MATTHEWS_UNDER,
    ]
    cmd.odds.fresh_props.assert_not_awaited()  # typing never fetches props


async def test_a_prop_single_is_priced_again_then_placed(cmd):
    await onboard(cmd.db)
    with_props(cmd)
    inter, view = await preview(cmd, MATTHEWS_OVER, stake=20)
    embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.title == "Confirm your single"
    assert "BOS @ TOR: **Auston Matthews Over 1.5 points** -105 (1.95) · dk" in embed.description
    cmd.odds.fresh_quotes.assert_not_awaited()  # no game market picked: no lines refresh
    cmd.odds.fresh_props.assert_awaited_once()
    await click(view)
    [placed] = await parlays.open_for(cmd.db, 1)
    selection = placed.legs[0].leg.selection
    assert selection == Selection("points", "over", 1.5, MATTHEWS)
    assert selection.player == "Auston Matthews" and placed.potential_payout == 39
    row = await cmd.db.fetchone("SELECT market, side, point, player_id, player FROM parlay_legs")
    assert dict(row) == {
        "market": "points",
        "side": "over",
        "point": 1.5,
        "player_id": MATTHEWS,
        "player": "Auston Matthews",
    }


async def test_a_prop_and_another_leg_on_its_game_are_refused(cmd):
    await onboard(cmd.db)
    with_props(cmd)
    inter, view = await preview(cmd, TOR_ML, MATTHEWS_OVER)
    assert view is None
    assert "One leg per game: BOS @ TOR is picked twice" in inter.followup.send.await_args.args[0]


async def test_a_prop_no_longer_offered_says_why(cmd):
    await onboard(cmd.db)
    with_props(cmd)
    stale = "Today's player props budget is spent; try again tomorrow."
    cmd.odds.fresh_props.return_value = PropBoard(A, (), None, stale)
    inter, view = await preview(cmd, MATTHEWS_OVER)
    text = inter.followup.send.await_args.args[0]
    assert view is None and "Leg 1 isn't on offer any more" in text and stale in text


async def test_a_moved_prop_price_asks_again(cmd):
    await onboard(cmd.db)
    with_props(cmd)
    _, view = await preview(cmd, MATTHEWS_OVER)
    with_props(cmd, over=2100)
    done = await click(view)
    assert "odds changed" in edited(done)["embed"].description
    assert await parlays.open_for(cmd.db, 1) == []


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
