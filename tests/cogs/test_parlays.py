import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from tests.betting import cash, onboard
from tests.fakes import (
    FakeChannel,
    FakeMessage,
    fake_interaction,
    fake_member,
    forbidden,
    frozen_datetime,
    http_error,
    invoke,
    invoke_checked,
    not_found,
)
from tests.fakes import member as guild_member
from vezina import names
from vezina.cogs import parlays as cog_mod
from vezina.config import Config, ParlaysConfig, WebConfig
from vezina.contracts.players import Player
from vezina.nhl.models import ScheduledGame
from vezina.odds import cache as odds_cache
from vezina.odds.cache import Event, Price, PropPrice, PropQuote, Quote
from vezina.odds.providers import NHLGame
from vezina.odds.service import (
    PROPS_UNAVAILABLE,
    OddsBoard,
    OddsService,
    OddsStatus,
    PropBoard,
)
from vezina.parlays import example
from vezina.parlays import store as parlays
from vezina.parlays.draft import Draft
from vezina.parlays.example import ExampleOdds
from vezina.parlays.placing import SLIP_TAKEN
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
from vezina.parlays.slip import ADDING, PARLAY, SAME_GAME, SLIP
from vezina.parlays.tree import GONE_OFF_OFFER, PROPS, draft_legs, locked
from vezina.parlays.view import SAME_GAME_ADDS
from vezina.permissions import NOT_MODERATOR
from vezina.services.cooldowns import Cooldown
from vezina.services.text import NHL_DOWN
from vezina.stocks import market
from vezina.stocks import store as stocks
from vezina.web import api as web_api
from vezina.web import links
from vezina.web.app import make_app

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

    channel = FakeChannel("the-books", cid=77)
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
    assert single and (single.status, single.payout) == (WON, 25)  # pays as a game or player bet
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
    assert text == f"Your game bet #{placed.id} has settled. Won: paid 20 points (+10)."
    assert env.user.send.await_args.kwargs["embed"].title == f"Game bet #{placed.id}"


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


# ---- outcome posts (vezina-b4q) ----------------------------------------------


def replied_to(channel: FakeChannel, n: int = 0) -> tuple[int, int, bool] | None:
    """The (message, channel, fail_if_not_exists) the channel's n-th send
    replied to, None for a plain message; mention_author off for a reply."""
    reference, mention_author = channel.replies[n]
    if reference is None:
        return None
    assert mention_author is False
    return reference.message_id, reference.channel_id, reference.fail_if_not_exists


async def outcome_rows(db) -> list[tuple]:
    rows = await db.fetchall(
        "SELECT parlay_id, tries, posted_at IS NOT NULL AS posted, message "
        "FROM parlay_outcome_posts ORDER BY parlay_id"
    )
    return [tuple(r) for r in rows]


async def test_a_won_public_bet_replies_to_its_slip_once_across_restarts(env, db):
    env.channel.no_pings = True  # every send mentions no one
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), public=True)
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    assert env.channel.sent == [f"<@1> won: game bet #{placed.id} paid 20 points (+10)."]
    assert replied_to(env.channel) == (900 + placed.id, 77, False)  # a deleted slip: plain
    assert await outcome_rows(db) == [(placed.id, 0, 1, "77:5000")]
    await env.cog.sweep(NOW)
    await env.cog.on_game_final(A)
    restarted = cog_mod.Parlays(cast(Any, env.bot), odds=cast(Any, env.cog.odds))
    await restarted.sweep(NOW)
    await restarted.settle(placed.id, NOW)
    assert len(env.channel.sent) == 1
    env.user.send.assert_not_awaited()  # a public bet isn't DM'd


async def test_lost_and_refunded_public_bets_post_their_outcome(env, db):
    lost = await bet(
        db, leg(A, Selection(MONEYLINE, "BOS")), leg(B, Selection(MONEYLINE, "COL")), public=True
    )
    refunded = await bet(db, leg(B, Selection(MONEYLINE, "MIN")), stake=25, public=True)
    env.results[A] = landing(A, 2, 3)
    await env.cog.on_game_final(A)  # its first leg lost: settled at once
    env.results[B] = landing(B, state="FUT", schedule="PPD")
    await env.cog.sweep(NOW)  # postponed: refunded
    assert env.channel.sent == [
        f"<@1> lost: 2-leg parlay #{lost.id} (10 points).",
        f"<@1>'s game bet #{refunded.id} was refunded (25 points).",
    ]
    assert replied_to(env.channel, 1) == (900 + refunded.id, 77, False)


async def test_a_private_bet_posts_no_outcome(env, db):
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    assert env.channel.sent == [] and await outcome_rows(db) == []
    env.user.send.assert_awaited_once()  # its DM, as before


async def test_a_refused_reply_posts_the_outcome_as_a_plain_message(env, db):
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), public=True)
    send = env.channel.send

    async def no_replies(content=None, **kwargs):
        if kwargs.get("reference") is not None:
            raise forbidden("Missing Permissions")  # no Read Message History
        return await send(content, **kwargs)

    env.channel.send = no_replies
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    assert env.channel.sent == [f"<@1> won: game bet #{placed.id} paid 20 points (+10)."]
    assert replied_to(env.channel) is None
    assert await outcome_rows(db) == [(placed.id, 0, 1, "77:5000")]


async def test_a_restart_before_the_slip_edit_redraws_the_slip_with_its_outcome(env, db):
    """Settled, then the bot stopped before editing the slip: the sweep
    posting the outcome still due redraws the slip first (vezina-gcm.4, V-X3)."""
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), public=True)
    slip = env.channel.messages[900 + placed.id] = FakeMessage(900 + placed.id)
    await parlays.grade_leg(db, placed.id, 1, WON, at=NOW)
    await parlays.settle(db, placed.id, at=NOW)  # committed; then the process died
    await env.cog.sweep(NOW)
    assert env.channel.sent == [f"<@1> won: game bet #{placed.id} paid 20 points (+10)."]
    assert slip.embed is not None  # redrawn
    fields = {f.name: f.value for f in slip.embed.fields}
    assert fields["Result"] == "Won: paid 20 points (+10)"


async def test_a_failed_outcome_post_is_tried_again_by_the_next_sweep(env, db):
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), public=True)
    send = env.channel.send
    env.channel.send = AsyncMock(side_effect=http_error(503))
    env.results[A] = landing(A, 2, 3)
    await env.cog.on_game_final(A)  # the reply, then the plain message: both fail
    assert env.channel.send.await_count == 2
    assert (await parlays.get(db, placed.id)).status == WON  # type: ignore[union-attr]
    assert await outcome_rows(db) == [(placed.id, 1, 0, None)]
    env.channel.send = send  # Discord is back
    await env.cog.sweep(NOW)
    await env.cog.sweep(NOW)
    assert env.channel.sent == [f"<@1> won: game bet #{placed.id} paid 20 points (+10)."]
    assert await outcome_rows(db) == [(placed.id, 1, 1, "77:5000")]


async def test_an_outcome_post_failing_every_time_is_given_up(env, db, monkeypatch, caplog):
    monkeypatch.setattr(cog_mod, "OUTCOME_TRIES", 3)
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), public=True)
    env.bot.get_partial_messageable = lambda cid: SimpleNamespace(
        send=AsyncMock(side_effect=OSError("connection reset")),
        get_partial_message=lambda mid: FakeMessage(mid),
    )
    env.results[A] = landing(A, 2, 3)
    with caplog.at_level("INFO"):
        for _ in range(5):
            await env.cog.sweep(NOW)  # the settling send, then two more: given up
    assert await outcome_rows(db) == [(placed.id, 3, 0, None)]
    assert caplog.text.count(f"couldn't post the outcome of bet {placed.id}") == 2
    assert f"gave up posting the outcome of bet {placed.id}" in caplog.text


async def test_a_bet_settled_before_outcome_posts_is_never_posted(env, db):
    """No row, no post: bets settled before migration 067 stay quiet."""
    placed = await bet(db, leg(A, Selection(MONEYLINE, "TOR")), public=True)
    await parlays.grade_leg(db, placed.id, 1, WON, at=NOW)
    await parlays.settle(db, placed.id, at=NOW)
    await db.execute("DELETE FROM parlay_outcome_posts")
    await env.cog.sweep(NOW)
    assert env.channel.sent == []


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


def on_first_example(placed: Leg) -> Leg:
    """`placed` moved onto the first example game (vezina.parlays.example)."""
    game = example.EXAMPLE_GAMES[0]
    return replace(placed, game_id=game.game_id, away=game.away, home=game.home)


async def test_the_example_game_is_never_settled_or_voided_from_the_nhl(env, db):
    example_leg = on_first_example(leg(A, Selection(MONEYLINE, "DEBUG")))
    placed = await bet(db, example_leg)
    await env.cog.on_game_final(example_leg.game_id)
    await env.cog.sweep(START + timedelta(hours=1000))  # long past void_after_hours
    after = await parlays.get(db, placed.id)
    assert after and after.status == OPEN and after.legs[0].grade is None
    env.bot.nhl.landing.assert_not_awaited()
    assert journaled(env, "parlay_leg_void") == []


@pytest.mark.parametrize(("debug", "service"), [(True, ExampleOdds), (False, OddsService)])
async def test_debug_puts_the_example_game_in_the_odds_service(db, debug, service):
    odds_db = await odds_cache.open_cache(":memory:")
    config = Config()
    bot = SimpleNamespace(
        db=db,
        odds_db=odds_db,
        config=replace(config, bot=replace(config.bot, debug=debug)),
        nhl=SimpleNamespace(roster=AsyncMock()),
    )
    try:
        assert type(cog_mod.Parlays(cast(Any, bot)).odds) is service
    finally:
        await odds_db.close()


async def test_odds_and_props_show_the_example_games_with_debug(db):
    odds_db = await odds_cache.open_cache(":memory:")
    odds = ExampleOdds(Config(), db, odds_db)  # no NHL game stored: no odds call
    bot = SimpleNamespace(db=db, config=Config(), journal=MagicMock(), get_cog=lambda name: None)
    cog = cog_mod.Parlays(cast(Any, bot), odds=odds)
    channel = FakeChannel("the-books", cid=77)

    def ask():
        return fake_interaction(
            user=user(), channel=channel, client=bot, created_at=datetime.now(UTC)
        )

    try:
        lines = ask()
        await invoke(cog.odds_command, cog, lines)
        embed = lines.followup.send.await_args.kwargs["embed"]
        game, second, third = embed.fields  # the three examples, the earliest first
        assert game.name.startswith("EXAMPLE @ DEBUG · ")
        assert second.name.startswith("SAMPLE @ DEMO · ")
        assert third.name.startswith("MOCK @ DRILL · ")
        assert "Moneyline: EXAMPLE +130 (2.30) · DEBUG -150 (1.667)" in game.value
        assert "Puck line: EXAMPLE +1.5" in game.value and "*example*" in game.value
        assert "`/props`" in embed.description
        props = ask()
        await invoke(cog.props_command, cog, props, str(example.EXAMPLE_GAMES[0].game_id))
        embed = props.followup.send.await_args.kwargs["embed"]
        assert embed.title.startswith("Player props: EXAMPLE @ DEBUG")
        assert {f.name for f in embed.fields} == {
            "Anytime goal",
            "Points",
            "Assists",
            "Shots on goal",
            "Saves",
        }
        assert "Prices just now old" in embed.description  # view.age_text of 0
    finally:
        await odds.close()
        await odds_db.close()


# ---- commands ---------------------------------------------------------------


@pytest.fixture
def cmd(db):
    """The cog with its commands' world: odds two hours before two games, the
    NHL's schedule, #the-books (where /bet is used and public slips go), a
    channel that refuses pings."""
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
        return OddsBoard(shown, min(q.fetched_at for q in shown), None)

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
        bet_games=AsyncMock(
            return_value=[NHLGame(A, "BOS", "TOR", start), NHLGame(B, "COL", "MIN", start)]
        ),
        game_players=AsyncMock(return_value=None),  # the rosters, for the panel's props
    )
    schedule = [
        ScheduledGame(A, "BOS", "TOR", start, "FUT"),
        ScheduledGame(B, "COL", "MIN", start, "PRE"),
    ]
    channel = FakeChannel("the-books", cid=77, no_pings=True)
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
        guilds=[SimpleNamespace(get_member=lambda uid: None, text_channels=[channel])],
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
    assert "/props" not in embed.description  # no props offered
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


async def test_bets_and_bet_history_render(cmd):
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
        f"Game bet #{lost.id}",
        f"Game bet #{single.id}",
    ]
    assert "Record (W-L-P) **1-1-0** · staked 40 · returned 49 · profit +9" in embed.description
    assert f"Best hit: game bet #{single.id}, 49 points on 30 (+19)" in embed.description
    assert not hasattr(cmd.cog, "leaderboard")  # one /leaderboard: the stocks cog's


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
    # with the chart of their net worth (stocks.worth) as the embed's image
    file = call.kwargs["file"]
    assert file.filename == "balance.png"
    assert call.kwargs["embed"].image.url == "attachment://balance.png"
    assert file.fp.read().startswith(b"\x89PNG")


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
    assert inter.followup.send.await_args.args[0] == NHL_DOWN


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
    assert entry["line"].startswith("🚫 <@9> voided <@1>'s game bet #")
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
    assert owner.send.await_args.args[0].startswith(f"Your game bet #{placed.id} has settled")
    assert journaled(cmd, "parlay_void") == []


async def test_void_of_a_public_bet_posts_its_outcome_when_it_settles_it(cmd):
    """cmd's channel refuses pings: every outcome post mentions no one."""
    tor, col = leg(A, Selection(MONEYLINE, "TOR")), leg(B, Selection(MONEYLINE, "COL"))
    whole = await bet(cmd.db, tor, stake=25, public=True)
    one_leg = await bet(cmd.db, tor, col, public=True)
    decided = await bet(cmd.db, tor, col, public=True)
    await parlays.grade_leg(cmd.db, decided.id, 2, WON)

    async def void(*args) -> None:
        mod = fake_interaction(user=fake_member(9), client=cmd.bot)
        await cmd.cog.void.callback(cmd.cog, mod, *args)

    await void(whole.id, "bug")
    assert cmd.channel.sent == [f"<@1>'s game bet #{whole.id} was refunded (25 points)."]
    assert replied_to(cmd.channel) == (900 + whole.id, 77, False)
    await void(one_leg.id, "bad line", 1)
    assert len(cmd.channel.sent) == 1  # still open: nothing posted
    await void(decided.id, "bad line", 1)
    assert cmd.channel.sent[1:] == [f"<@1> won: 2-leg parlay #{decided.id} paid 20 points (+10)."]
    await cmd.cog.sweep()  # posted already: never again
    assert len(cmd.channel.sent) == 2


async def test_void_of_a_decided_public_bet_posts_its_outcome_once(cmd):
    placed = await bet(cmd.db, leg(A, Selection(MONEYLINE, "TOR")), public=True)
    await parlays.grade_leg(cmd.db, placed.id, 1, LOST)  # a restart before it settled
    mod = fake_interaction(user=fake_member(9), client=cmd.bot)
    await cmd.cog.void.callback(cmd.cog, mod, placed.id, "too late")
    assert "already settled (lost)" in mod.followup.send.await_args.args[0]
    assert cmd.channel.sent == [f"<@1> lost: game bet #{placed.id} (10 points)."]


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
    cmd.odds.fresh_quotes.return_value = OddsBoard(tuple(quotes), at, None)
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


# the cog's commands (vezina-l09): registered only with [parlays] enabled
BETTING_COMMANDS = (
    "odds",
    "props",
    "bet",
    "bets",
    "bet-history",
    "bet-void",
    "bet-status",
    "balance",
)


async def test_disabled_parlays_register_no_commands_loops_or_odds_cache(tmp_path):
    bot = await _loaded_bot(tmp_path, enabled=False)
    try:
        assert bot.get_cog("Parlays") is None  # so no odds or settlement loop runs
        for name in BETTING_COMMANDS:
            assert bot.tree.get_command(name) is None, name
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
        for name in BETTING_COMMANDS:
            assert bot.tree.get_command(name) is not None, name
        assert bot.tree.get_command("parlay") is None  # vezina-l09: no /parlay group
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
    """Auston Matthews' points line in BOS @ TOR, as /props fetched it."""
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
    await cmd.cog.odds_command.callback(cmd.cog, lines)  # /odds points at them
    assert "`/props`" in lines.followup.send.await_args.kwargs["embed"].description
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


# ---- /bet: the bet slip panel (vezina-90e) ------------------------------


async def open_panel(cmd, user_id: int = 1):
    """/bet; returns (its interaction, the panel or None)."""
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
    cmd.odds.fresh_quotes.return_value = OddsBoard((), None, unavailable)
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
    assert embed.title == "Hock(b)et(ting)" and "No legs yet." in embed.description
    assert embed.footer.text is None  # no rules footer (vezina-8qh)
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
    assert embed.title == "Hock(b)et(ting)"
    assert "**Game bet**\n1. BOS @ TOR" in embed.description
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
    assert form.title == "Place your game bet"
    assert form.children[0].description == "You have 100 points. A win pays 1.666 times the stake."
    [placed] = await parlays.open_for(cmd.db, 1)
    assert (placed.kind, placed.stake, placed.legs[0].leg.odds_milli) == ("Game bet", 40, 1666)
    assert placed.legs[0].leg.start == cmd.start  # the NHL's start
    assert await cash(cmd.db) == market.STARTING - 40
    receipt = edited(sent)
    assert receipt["content"] == f"Placed: game bet #{placed.id}."
    assert receipt["embed"].title == f"Game bet #{placed.id}" and receipt["view"] is None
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
    assert "posted in #the-books" in edited(sent)["content"]
    assert journaled(cmd, "parlay_placed")[0]["public"] is True


async def test_a_public_bet_from_the_panel_posts_in_the_books_wherever_bet_was_used(cmd):
    """vezina-8qh: like the bet page's, a public bet's slip goes to #the-books,
    not to the channel /bet was used in; without #the-books it is placed, not
    posted."""
    _, panel = await with_legs(cmd, TOR_ML)
    elsewhere = FakeChannel("general", cid=5, no_pings=True)
    panel.command.channel = elsewhere  # /bet used in #general
    form, sent = await place_from(panel, "10", public=True)
    assert [(o.label, o.description) for o in form.audience.options] == [
        ("Only me", None),
        ("Post to #the-books", None),
    ]
    [placed] = await parlays.open_for(cmd.db, 1)
    assert elsewhere.messages == {} and len(cmd.channel.messages) == 1
    posted = f"Placed: game bet #{placed.id}. Its slip is posted in #the-books."
    assert edited(sent)["content"] == posted
    cmd.bot.guilds[0].text_channels = []  # no #the-books
    _, panel = await with_legs(cmd, COL_ML)
    _, sent = await place_from(panel, "10", public=True)
    [_, unposted] = await parlays.open_for(cmd.db, 1)
    assert edited(sent)["content"] == (
        f"Placed: game bet #{unposted.id}. It couldn't be posted in #the-books, so only you see it."
    )
    assert unposted.message is None and len(cmd.channel.messages) == 1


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
    assert (fields["Stake"], fields["Total Payment"]) == ("40 points", "64 points")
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
    assert placed.kind == "Game bet" and placed.legs[0].leg.game_id == A


async def test_a_leg_comes_off_at_puck_drop_with_the_next_click(cmd, monkeypatch):
    _, panel = await with_legs(cmd, TOR_ML)
    monkeypatch.setattr(cog_mod, "datetime", frozen_datetime(cmd.start + timedelta(minutes=1)))
    clicked = await press(panel, "Add leg")
    text = description(clicked)
    assert "**BOS @ TOR: TOR moneyline is off your slip: its game has started.**" in text
    assert "No legs yet." in text and "No other game has odds right now." in text
    assert buttons(panel)["Add leg"] and not buttons(panel)["Place"]


async def test_a_game_the_nhl_lists_as_started_comes_off_with_the_next_click(cmd):
    _, panel = await with_legs(cmd, TOR_ML)
    cmd.schedule[0] = ScheduledGame(A, "BOS", "TOR", cmd.start, "LIVE")  # before the odds' start
    clicked = await press(panel, "Add leg")
    text = description(clicked)
    assert "**BOS @ TOR: TOR moneyline is off your slip: its game has started.**" in text
    assert [o.value for o in menu(panel).options] == [str(B)]  # nor offered again


async def test_bet_leaves_out_a_game_the_nhl_starts_before_the_odds_say(cmd):
    await onboard(cmd.db)
    earlier = datetime.now(UTC) - timedelta(minutes=1)
    cmd.schedule[1] = ScheduledGame(B, "COL", "MIN", earlier, "PRE")
    _, panel = await open_panel(cmd)
    assert [o.value for o in menu(panel).options] == [str(A)]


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
    await pick(panel, str(A))
    assert [o.label for o in menu(panel).options] == ["Winner", "Total goals", "Player bets"]
    cmd.odds.fresh_props.assert_not_awaited()  # fetched once Player bets are picked
    await pick(panel, PROPS)
    [game, _] = cmd.odds.fresh_props.await_args.args
    assert game == NHLGame(A, "BOS", "TOR", cmd.start)  # as /props fetches them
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
    for value in (str(A), PROPS, "TOR:0", str(MATTHEWS), MATTHEWS_OVER):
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


async def test_a_failure_once_the_bet_is_stored_never_places_it_twice(cmd, monkeypatch):
    _, panel = await with_legs(cmd, TOR_ML)
    second = (await press(panel, "Place")).response.send_modal.await_args.args[0]
    # after store.place: the receipt
    monkeypatch.setattr(cog_mod, "slip_embed", MagicMock(side_effect=RuntimeError("boom")))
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


async def test_a_failed_journal_still_places_the_bet(cmd, caplog):
    """Betting.place raises only with nothing stored: a journal failing once
    the bet is stored is logged (vezina-gcm.4, V-30)."""
    _, panel = await with_legs(cmd, TOR_ML)
    cmd.bot.journal.write.side_effect = RuntimeError("disk full")
    with caplog.at_level("ERROR"):
        _, sent = await place_from(panel, "10")
    [placed] = await parlays.open_for(cmd.db, 1)
    assert edited(sent)["content"] == f"Placed: game bet #{placed.id}."
    assert panel.finished and "journaling bet" in caplog.text


async def test_a_slip_that_fails_to_post_still_says_the_bet_is_placed(cmd, caplog, monkeypatch):
    _, panel = await with_legs(cmd, TOR_ML)
    cmd.channel.send = AsyncMock(side_effect=aiohttp.ClientOSError("connection reset"))
    with caplog.at_level("ERROR"):
        _, sent = await place_from(panel, "10", public=True)
    [placed] = await parlays.open_for(cmd.db, 1)
    assert edited(sent)["content"] == (
        f"Placed: game bet #{placed.id}. It couldn't be posted in #the-books, so only you see it."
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
        f"Placed: game bet #{posted.id}. Its slip is posted in #the-books, but it won't show "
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


async def test_the_nhl_unreachable_gives_the_placing_cooldown_back(cmd):
    """Nothing placed, the cooldown given back (vezina-gcm.4, V-29)."""
    cmd.cog.placing = Cooldown(timedelta(seconds=15))
    _, panel = await with_legs(cmd, TOR_ML)
    cmd.bot.nhl.schedule.side_effect = httpx.ConnectError("down")
    _, sent = await place_from(panel, "10")
    assert NHL_DOWN in description(sent)
    cmd.bot.nhl.schedule.side_effect = None  # back at once
    await place_from(panel, "10")
    assert len(await parlays.open_for(cmd.db, 1)) == 1


async def test_a_failure_storing_the_bet_leaves_the_panel_working(cmd, monkeypatch):
    """store.place raising (not BetError) rolls everything back: the panel
    isn't left finished and dead, and the cooldown is given back
    (vezina-gcm.4, V-30)."""
    cmd.cog.placing = Cooldown(timedelta(seconds=15))
    _, panel = await with_legs(cmd, TOR_ML)
    real_place = parlays.place
    monkeypatch.setattr(parlays, "place", AsyncMock(side_effect=OverflowError("too large")))
    with pytest.raises(OverflowError):  # discord.py hands it to on_error: PANEL_FAILED
        await place_from(panel, "10")
    assert not panel.finished and await cash(cmd.db) == market.STARTING
    clicked = await press(panel, "Add leg")
    assert clicked.edit_original_response.await_count == 1  # the click is answered
    await press(panel, "Back to slip")
    monkeypatch.setattr(parlays, "place", real_place)
    await place_from(panel, "10")
    assert len(await parlays.open_for(cmd.db, 1)) == 1


async def test_a_bet_cancelled_once_stored_leaves_the_panel_finished(cmd):
    """Cancelled (a shutdown) while posting a placed bet's slip: the panel
    isn't opened again, so it can't place the slip a second time, and the
    placing cooldown stays charged (rc8 review P4-3)."""
    cmd.cog.placing = Cooldown(timedelta(seconds=15))
    _, panel = await with_legs(cmd, TOR_ML)
    cmd.cog.books_poster = lambda: AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await place_from(panel, "10", public=True)
    assert panel.finished and len(await parlays.open_for(cmd.db, 1)) == 1
    assert cmd.cog.placing.wait(1, datetime.now(UTC)) is not None


async def test_odds_that_cant_be_refreshed_keep_the_slips_legs(cmd):
    _, panel = await with_legs(cmd, TOR_ML, COL_ML)
    unavailable = "Odds are unavailable right now."
    cmd.odds.fresh_quotes.return_value = OddsBoard((), None, unavailable)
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
    """vezina-l09: a game bet first, then Add leg -> Bet type: Add player bet,
    straight to its game's teams (vezina-8qh: no bet type menu)."""
    await onboard(cmd.db)
    with_props(cmd)  # Auston Matthews over 1.5 points at 1.95
    cmd.odds.game_players.return_value = [Player(MATTHEWS, "Auston", "Matthews", "TOR", "C", 34)]
    _, panel = await open_panel(cmd)
    assert menu(panel).placeholder == "Pick a game"  # no parlay type to pick first
    assert buttons(panel) == {"Back to slip": True}  # its first menu
    await pick(panel, str(A))
    await pick(panel, MONEYLINE)
    one = await pick(panel, TOR_ML)
    assert "\n**Game bet**\n1. BOS @ TOR" in description(one)  # one leg alone
    assert "Add leg" not in description(one)  # its kind heads the legs (vezina-kv6)
    await press(panel, "Add leg")
    assert menu(panel).placeholder == "Bet type"
    assert [(o.label, o.value, o.description) for o in menu(panel).options] == [
        ("Add another game", PARLAY, None),
        ("Add player bet", SAME_GAME, "Same-game parlay adds 0.85 multiplier"),
    ]
    assert buttons(panel) == {"Back to slip": True}  # its first menu
    await pick(panel, SAME_GAME)  # straight to the teams: its props fetched
    assert menu(panel).placeholder == "Pick a team"
    assert [o.value for o in menu(panel).options] == ["TOR:0"]
    assert buttons(panel) == {"Back": True, "Back to slip": True}
    for value in ("TOR:0", str(MATTHEWS)):
        await pick(panel, value)
    two = await pick(panel, MATTHEWS_OVER)
    embed = edited(two)["embed"]
    assert embed.title == "Hock(b)et(ting)"
    assert "\n**Same game parlay**\n1. BOS @ TOR" in embed.description
    assert (
        "Odds multiplied 3.248, \N{MULTIPLICATION SIGN} 0.85 legs 2 onward = 2.761"
    ) in embed.description
    assert SAME_GAME_ADDS in embed.description
    assert {f.name: f.value for f in embed.fields} == {"Odds": "+176 (2.761)"}
    fetched = cmd.odds.fresh_props.await_count
    more = await press(panel, "Add leg")  # its game: straight to its player bets, fetched again
    assert cmd.odds.fresh_props.await_count == fetched + 1
    # Matthews, its one player, has his leg: nothing left, back on the slip
    assert panel.state.mode == SLIP
    assert description(more).startswith("**No other bet on this game fits your slip.**")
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
    assert receipt["embed"].footer.text == "Same game parlay, odds multiplied x 0.85 legs 2 onward"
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
    assert owner.send.await_args.kwargs["embed"].footer.text == (
        "Same game parlay, odds multiplied x 0.90 legs 2 onward"  # the factor it was placed with
    )


# --- bet links (vezina-ojs.2) ---------------------------------------------------

PUBLIC_URL = "https://bets.example.com"


def links_on(cmd, served: bool = True):
    """[web] enabled, the page served (cogs.web's runner up) or not."""
    config = cmd.bot.config
    cmd.bot.config = replace(
        config,
        parlays=replace(config.parlays, enabled=True),
        web=WebConfig(enabled=True, public_url=PUBLIC_URL),
    )
    web = SimpleNamespace(runner=object() if served else None)
    cmd.bot.get_cog = lambda name: web if name == "Web" else None


def link_buttons(view) -> list[discord.ui.Button]:
    return [b for b in view.children if isinstance(b, discord.ui.Button) and b.url]


async def link_rows(db) -> int:
    row = await db.fetchone("SELECT COUNT(*) AS n FROM bet_links")
    return row["n"] if row else 0


async def test_bet_links_off_give_no_buttons_and_no_rows(cmd):
    _, panel = await with_legs(cmd, TOR_ML)
    assert panel.link is None and link_buttons(panel) == []
    _, sent = await place_from(panel, "10")
    assert edited(sent)["view"] is None
    assert await link_rows(cmd.db) == 0


async def test_web_enabled_but_not_served_gives_no_links(cmd):
    links_on(cmd, served=False)
    _, panel = await with_legs(cmd, TOR_ML)
    assert panel.link is None and link_buttons(panel) == []
    _, sent = await place_from(panel, "10")
    assert edited(sent)["view"] is None
    assert await link_rows(cmd.db) == 0


async def test_the_panel_opens_its_own_link_in_the_browser(cmd):
    links_on(cmd)
    await onboard(cmd.db)
    _, panel = await open_panel(cmd)
    [button] = link_buttons(panel)  # on the game menu
    assert button.label == cog_mod.OPEN_IN_BROWSER
    assert panel.link is not None and button.url == f"{PUBLIC_URL}/{panel.link}"
    link = await links.lookup(cmd.db, panel.link, datetime.now(UTC))
    assert link is not None and link.user_id == 1
    assert (link.draft, link.parlay_id) == (None, None)  # the page starts empty, like the panel
    await pick(panel, str(A))
    await pick(panel, MONEYLINE)
    await pick(panel, TOR_ML)
    assert buttons(panel) == {
        "Add leg": True,
        "Remove leg": True,
        "Clear": True,
        "Place": True,
        cog_mod.REFRESH: True,
        cog_mod.OPEN_IN_BROWSER: True,
    }
    assert [b.url for b in link_buttons(panel)] == [button.url]  # one link per panel
    assert await link_rows(cmd.db) == 1
    await panel.on_timeout()
    assert buttons(panel) == {
        "Add leg": False,
        "Remove leg": False,
        "Clear": False,
        "Place": False,
        cog_mod.REFRESH: False,
        cog_mod.OPEN_IN_BROWSER: True,  # the link outlives the panel
    }


async def test_a_new_bet_panel_revokes_the_members_older_draft_link(cmd):
    links_on(cmd)
    _, old = await with_legs(cmd, TOR_ML)
    older = old.link
    assert older is not None
    _, new = await open_panel(cmd)
    assert new.link is not None and new.link != older
    now = datetime.now(UTC)
    assert await links.lookup(cmd.db, older, now) is None  # one live draft link
    assert await links.lookup(cmd.db, new.link, now) is not None
    await press(old, "Add leg")  # the older panel carries on without its link
    assert (old.link, old.version) == (None, None) and link_buttons(old) == []
    assert cog_mod.REFRESH not in buttons(old)
    await press(old, "Back to slip")
    _, sent = await place_from(old, "10")
    [placed] = await parlays.open_for(cmd.db, 1)
    assert edited(sent)["content"].startswith(f"Placed: game bet #{placed.id}.")


async def test_a_bet_placed_from_the_panel_keeps_its_link_on_the_receipt_only(cmd):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    token = panel.link
    _, sent = await place_from(panel, "10", public=True)
    [placed] = await parlays.open_for(cmd.db, 1)
    [button] = link_buttons(edited(sent)["view"])  # the panel's message: ephemeral
    assert (button.label, button.url) == (cog_mod.BET_IN_BROWSER, f"{PUBLIC_URL}/{token}")
    link = await links.lookup(cmd.db, token, datetime.now(UTC))
    assert link is not None and link.parlay_id == placed.id  # the same link shows the bet
    [message] = cmd.channel.messages.values()  # the public slip: no link
    assert message.view is None and token not in str(message.embed.to_dict())
    assert token not in str(cmd.bot.journal.mock_calls)
    assert await link_rows(cmd.db) == 1


async def test_a_bet_whose_panel_link_is_gone_gets_a_new_one(cmd):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    revoked = panel.link
    assert revoked is not None
    await links.revoke(cmd.db, revoked)
    _, sent = await place_from(panel, "10")
    assert panel.link is None and panel.version is None  # on its own from then on
    [placed] = await parlays.open_for(cmd.db, 1)
    [button] = link_buttons(edited(sent)["view"])
    token = (button.url or "").removeprefix(f"{PUBLIC_URL}/")
    assert token != revoked
    link = await links.lookup(cmd.db, token, datetime.now(UTC))
    assert link is not None and link.parlay_id == placed.id


async def test_a_failing_bet_link_still_shows_the_receipt(cmd, monkeypatch, caplog):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    token = panel.link
    assert token is not None
    await links.revoke(cmd.db, token)  # the receipt needs a link of its own
    monkeypatch.setattr(links, "link_placed", AsyncMock(side_effect=RuntimeError("db")))
    _, sent = await place_from(panel, "10")
    [placed] = await parlays.open_for(cmd.db, 1)
    receipt = edited(sent)
    assert receipt["content"] == f"Placed: game bet #{placed.id}." and receipt["view"] is None
    assert f"the link of bet {placed.id} failed" in caplog.text
    assert token not in caplog.text


# --- the link's draft, shared with the bet page (vezina-ojs.8) -----------------


async def link_of(cmd, token):
    link = await links.lookup(cmd.db, token, datetime.now(UTC))
    assert link is not None
    return link


async def page_saves(cmd, token, draft: Draft) -> int:
    """The bet page saving `draft` on the link, on its version of now."""
    link = await link_of(cmd, token)
    saved = await links.save_draft(cmd.db, token, draft, link.version, datetime.now(UTC))
    assert isinstance(saved, int)
    return saved


async def page_places(cmd, token):
    """The bet page placing the link's draft, as vezina-ojs.4 is to: at the
    prices on offer, claiming the draft's version."""
    now = datetime.now(UTC)
    link = await link_of(cmd, token)
    assert link.draft is not None
    betting = cmd.cog.betting()
    offered, _ = await betting.panel_offers(now)
    found, refused = draft_legs(link.draft, offered, now)
    assert not refused
    agreed = locked([offer for offer in found if offer is not None])
    claim = links.claim(cmd.db, token, link.user_id, link.version, now)
    return await betting.place(link.user_id, link.draft, agreed, poster=None, now=now, claim=claim)


async def test_without_web_the_panel_reads_and_saves_no_draft(cmd, monkeypatch):
    for name in ("lookup", "save_draft", "claim"):
        monkeypatch.setattr(links, name, MagicMock(side_effect=AssertionError(name)))
    _, panel = await with_legs(cmd, TOR_ML, COL_ML)
    assert (panel.link, panel.version) == (None, None)
    assert cog_mod.REFRESH not in buttons(panel)
    await press(panel, "Remove leg")
    assert cog_mod.REFRESH not in buttons(panel)
    await press(panel, "Back to slip")
    _, sent = await place_from(panel, "10")
    [placed] = await parlays.open_for(cmd.db, 1)
    assert edited(sent)["content"] == f"Placed: 2-leg parlay #{placed.id}."


async def test_the_panel_saves_its_slip_on_its_link_with_every_change(cmd):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)  # three picks, one change
    link = await link_of(cmd, panel.link)
    assert (link.draft, link.version) == (Draft((TOR_ML,)), 1) and panel.version == 1
    await press(panel, "Add leg")  # a menu: the slip is the same
    await press(panel, "Back to slip")
    assert (await link_of(cmd, panel.link)).version == 1
    await press(panel, "Clear")
    link = await link_of(cmd, panel.link)
    assert (link.draft, link.version) == (Draft(), 2) and panel.version == 2


async def test_refresh_shows_the_slip_the_page_saved(cmd):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    version = await page_saves(cmd, panel.link, Draft((TOR_ML, COL_ML), 25, True))
    clicked = await press(panel, cog_mod.REFRESH)
    assert panel.state.draft() == Draft((TOR_ML, COL_ML), 25, True)
    assert panel.version == version  # read, not saved again
    assert (await link_of(cmd, panel.link)).version == version
    assert cog_mod.CHANGED_IN_BROWSER in description(clicked)
    assert "**2-leg parlay**" in edited(clicked)["embed"].description
    clicked = await press(panel, cog_mod.REFRESH)  # nothing new
    assert cog_mod.CHANGED_IN_BROWSER not in description(clicked)


async def test_legs_changed_on_the_page_close_the_menu_and_drop_the_click(cmd):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    await press(panel, "Add leg")
    assert panel.state.mode == ADDING
    await page_saves(cmd, panel.link, Draft((COL_ML,)))
    clicked = await pick(panel, str(B))  # picked on the old legs' menu
    assert panel.state.mode == SLIP and panel.state.draft() == Draft((COL_ML,))
    assert cog_mod.CHANGED_IN_BROWSER in description(clicked)
    assert "Remove leg" in buttons(panel)


async def test_a_stake_changed_on_the_page_keeps_the_click(cmd):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    await page_saves(cmd, panel.link, Draft((TOR_ML,), 30, True))
    await press(panel, "Add leg")
    assert panel.state.mode == ADDING
    assert (panel.state.stake, panel.state.public) == (30, True)


async def test_a_leg_the_page_saved_that_isnt_on_offer_comes_off(cmd):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    gone = f"{A}:pl:TOR:-1.5"  # no puck line on offer
    await page_saves(cmd, panel.link, Draft((TOR_ML, gone)))
    clicked = await press(panel, cog_mod.REFRESH)
    assert panel.state.draft() == Draft((TOR_ML,))
    # named by its pick, as the page names it (slip.key_title)
    assert f"TOR -1.5 puck line is off your slip: {GONE_OFF_OFFER}" in description(clicked)
    link = await link_of(cmd, panel.link)  # the page's legs kept (V-05)
    assert (link.draft, link.version) == (Draft((TOR_ML, gone)), panel.version)
    await press(panel, "Clear")  # a change made on the panel saves its slip
    assert (await link_of(cmd, panel.link)).draft == Draft()


async def test_legs_unpriced_for_now_stay_on_the_pages_slip(cmd):
    """Odds that can't be refreshed for a while take the page's legs off
    the panel's slip, not off the link's: the page keeps them (vezina-gcm.4,
    V-05: a click on the panel used to save the emptied slip over them)."""
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    version = await page_saves(cmd, panel.link, Draft((TOR_ML, COL_ML), 25))
    cmd.odds.fresh_quotes.return_value = OddsBoard((), None, "Odds are down.")
    await press(panel, cog_mod.REFRESH)
    assert panel.state.draft() == Draft((), 25)
    cmd.odds.fresh_quotes.return_value = cmd.board()
    await press(panel, cog_mod.REFRESH)
    link = await link_of(cmd, panel.link)
    assert (link.draft, link.version) == (Draft((TOR_ML, COL_ML), 25), version)


async def test_a_player_bet_the_page_prices_stays_on_the_panels_slip(cmd):
    """The panel prices the page's draft as the page does (Betting.draft_offers):
    a player bet past the props cache's age is refreshed, not taken off and
    saved away (vezina-gcm.4, V-05)."""
    links_on(cmd)
    with_props(cmd)  # fresh_props hands back fresh props
    _, panel = await with_legs(cmd, TOR_ML)
    page_draft = Draft((TOR_ML, MATTHEWS_OVER), 25)
    version = await page_saves(cmd, panel.link, page_draft)
    cmd.odds.prop_quotes.return_value = []  # the cache's copy is too old
    clicked = await press(panel, cog_mod.REFRESH)
    assert panel.state.draft() == page_draft
    assert GONE_OFF_OFFER not in description(clicked)
    link = await link_of(cmd, panel.link)
    assert (link.draft, link.version) == (page_draft, version)


async def test_a_save_on_an_old_version_shows_the_pages_slip(cmd):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    await page_saves(cmd, panel.link, Draft((COL_ML,), 5))
    panel.state.clear()  # a change made on the version the panel read before
    shown = fake_interaction(user=user())
    await shown.response.defer()
    await panel.show(shown, datetime.now(UTC))
    assert panel.state.draft() == Draft((COL_ML,), 5)
    assert cog_mod.CHANGED_IN_BROWSER in description(shown)
    assert (await link_of(cmd, panel.link)).draft == Draft((COL_ML,), 5)  # the page's kept


async def test_place_shows_the_pages_slip_before_opening_the_form(cmd):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    await page_saves(cmd, panel.link, Draft((COL_ML,)))
    clicked = await press(panel, "Place")
    clicked.response.send_modal.assert_not_awaited()
    assert panel.state.draft() == Draft((COL_ML,))
    assert cog_mod.CHANGED_IN_BROWSER in description(clicked)
    clicked = await press(panel, "Place")  # on the page's slip now
    clicked.response.send_modal.assert_awaited_once()


async def test_a_bet_placed_on_the_page_turns_the_panel_into_its_receipt(cmd):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    token = panel.link
    await page_saves(cmd, token, Draft((TOR_ML,), 10))
    placement = await page_places(cmd, token)
    assert placement.parlay is not None
    clicked = await press(panel, "Add leg")
    receipt = edited(clicked)
    bet_id = placement.parlay.id
    assert receipt["content"] == f"Placed in your browser: game bet #{bet_id}."
    assert receipt["embed"].to_dict() == cog_mod.slip_embed(placement.parlay).to_dict()
    [button] = receipt["view"].children  # no betting controls: the bet's link only
    assert (button.label, button.url) == (cog_mod.BET_IN_BROWSER, f"{PUBLIC_URL}/{token}")
    assert panel.finished and panel.is_finished()
    clicked = await press(panel, "Place")
    assert clicked.sent == [(cog_mod.PANEL_CLOSED, {"ephemeral": True})]
    assert len(await parlays.open_for(cmd.db, 1)) == 1


async def test_a_form_sent_after_the_page_placed_places_nothing(cmd):
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    await page_saves(cmd, panel.link, Draft((TOR_ML,), 10))
    await press(panel, cog_mod.REFRESH)
    clicked = await press(panel, "Place")
    form = clicked.response.send_modal.await_args.args[0]
    placement = await page_places(cmd, panel.link)
    assert placement.parlay is not None
    form.stake._value = "40"
    form.audience._values = [cog_mod.PRIVATE_BET]
    sent = fake_interaction(user=user())
    await form.on_submit(sent)
    assert edited(sent)["content"] == f"Placed in your browser: game bet #{placement.parlay.id}."
    assert len(await parlays.open_for(cmd.db, 1)) == 1
    assert await cash(cmd.db) == market.STARTING - 10  # the page's stake, once


async def test_the_panel_and_the_page_placing_one_draft_at_once_place_one_bet(cmd):
    """No shared cooldown here (cmd's is 0 s): the link's claim alone keeps it to one."""
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    token = panel.link
    await page_saves(cmd, token, Draft((TOR_ML,), 10))
    await press(panel, cog_mod.REFRESH)
    form = (await press(panel, "Place")).response.send_modal.await_args.args[0]
    form.stake._value = "10"
    form.audience._values = [cog_mod.PRIVATE_BET]
    sent = fake_interaction(user=user())
    _, placement = await asyncio.gather(form.on_submit(sent), page_places(cmd, token))
    [placed] = await parlays.open_for(cmd.db, 1)
    assert await cash(cmd.db) == market.STARTING - 10  # debited once
    assert len(journaled(cmd, "parlay_placed")) == 1
    assert (await link_of(cmd, token)).parlay_id == placed.id
    if placement.parlay is None:  # the panel's won
        assert placement.taken and edited(sent)["content"] == f"Placed: game bet #{placed.id}."
    else:  # the page's won: the panel shows it
        assert placement.parlay.id == placed.id
        assert edited(sent)["content"] == f"Placed in your browser: game bet #{placed.id}."


async def test_the_panel_and_the_pages_api_placing_one_draft_at_once_place_one_bet(cmd):
    """The same race through the bet page's API (vezina.web.api): one bet."""
    links_on(cmd)
    web = cmd.bot.get_cog("Web")
    cmd.bot.get_cog = {"Web": web, "Parlays": cmd.cog}.get
    guild = SimpleNamespace(get_member={1: guild_member(1)}.get, text_channels=[cmd.channel])
    cmd.bot.guilds = [guild]
    _, panel = await with_legs(cmd, TOR_ML)
    token = panel.link
    await page_saves(cmd, token, Draft((TOR_ML,), 10))
    await press(panel, cog_mod.REFRESH)
    form = (await press(panel, "Place")).response.send_modal.await_args.args[0]
    form.stake._value = "10"
    form.audience._values = [cog_mod.PRIVATE_BET]
    sent = fake_interaction(user=user())
    version = (await link_of(cmd, token)).version
    async with TestClient(TestServer(make_app(cast(Any, cmd.bot)))) as client:
        _, response = await asyncio.gather(
            form.on_submit(sent),
            client.post(
                f"/{token}/api/place",
                json={"version": version, "public": False, "odds": [1666]},
                headers={web_api.PAGE_HEADER: "1"},
            ),
        )
        body = await response.json()
    [placed] = await parlays.open_for(cmd.db, 1)
    assert await cash(cmd.db) == market.STARTING - 10  # debited once
    assert len(journaled(cmd, "parlay_placed")) == 1
    assert (await link_of(cmd, token)).parlay_id == placed.id
    assert body["state"]["bet"]["id"] == placed.id  # the placed bet either way
    if response.status == 200:  # the page's won: the panel shows it
        assert edited(sent)["content"] == f"Placed in your browser: game bet #{placed.id}."
    else:  # the panel's won
        assert response.status == 409 and body["error"] in (SLIP_TAKEN, web_api.ALREADY_PLACED)
        assert edited(sent)["content"] == f"Placed: game bet #{placed.id}."


async def test_a_slip_the_page_changed_while_placing_is_not_placed(cmd):
    """Changed after the form's sending read the link, before the bet is
    stored: the claim refuses it, and the panel shows the page's slip."""
    links_on(cmd)
    _, panel = await with_legs(cmd, TOR_ML)
    token = panel.link
    board = cmd.odds.fresh_quotes.return_value
    changes = [Draft((COL_ML,), 5)]

    async def priced_while_the_page_saves(now):
        if changes:
            await page_saves(cmd, token, changes.pop())
        return board

    cmd.odds.fresh_quotes.side_effect = priced_while_the_page_saves
    _, sent = await place_from(panel, "10")
    assert await parlays.open_for(cmd.db, 1) == []
    assert await cash(cmd.db) == market.STARTING
    text = description(sent)
    assert SLIP_TAKEN in text and cog_mod.CHANGED_IN_BROWSER in text
    assert panel.state.draft() == Draft((COL_ML,), 5) and not panel.finished
    assert (await link_of(cmd, token)).parlay_id is None


# ---- the daily Three Stars (vezina-6bg) ----------------------------------------

STARS_DAY = date(2026, 12, 26)  # START, Sat 9 PM Eastern; NOW is 1 AM Sunday
NOON = datetime(2026, 12, 27, 17, tzinfo=UTC)  # Sunday noon Eastern


def stars_guild(env, members=(1, 2, 3, 4), name=names.THE_BOOKS, chunked=True):
    """#the-books (sends checked for no pings) in a guild of `members`."""
    channel = FakeChannel(name, cid=78, no_pings=True)
    present = {m: guild_member(m) for m in members}
    guild = SimpleNamespace(get_member=present.get, text_channels=[channel], chunked=chunked)
    env.bot.guilds = [guild]
    return channel


async def stars_rows(db) -> list[tuple[str, str | None]]:
    rows = await db.fetchall("SELECT day, message FROM three_stars_days")
    return [(r["day"], r["message"]) for r in rows]


async def test_the_days_three_stars_are_posted_once_settled_without_pings(env, db):
    channel = stars_guild(env)
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")), user_id=1, stake=10)  # +10
    await bet(db, leg(A, Selection(MONEYLINE, "TOR"), 3000), user_id=2, stake=20)  # +40
    await bet(db, leg(A, Selection(MONEYLINE, "BOS")), user_id=3)  # lost
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    await env.cog.post_three_stars(NOW)
    assert channel.sent == [
        "**Three Stars: Sat Dec 26**\n"
        "The day's biggest betting winners, by profit:\n"
        "⭐⭐⭐ <@2>: +40 points · best bet: game bet, paid 60\n"
        "⭐⭐ <@1>: +10 points · best bet: game bet, paid 20"
    ]
    assert await stars_rows(db) == [("2026-12-26", "78:5000")]
    await env.cog.post_three_stars(NOW + timedelta(minutes=5))
    restarted = cog_mod.Parlays(cast(Any, env.bot), odds=cast(Any, SimpleNamespace()))
    await restarted.post_three_stars(NOW + timedelta(minutes=10))
    assert len(channel.sent) == 1


async def test_the_three_stars_wait_for_the_members_to_be_cached(env, db):
    """A guild still chunking its members: the day isn't ranked (nor marked
    done for want of a winner) until every member is cached (vezina-gcm.4,
    V-X2)."""
    channel = stars_guild(env, members=(), chunked=False)
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")), user_id=1, stake=10)
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    await env.cog.post_three_stars(NOW)
    assert channel.sent == [] and await stars_rows(db) == []
    channel = stars_guild(env)  # chunked: every member cached
    await env.cog.post_three_stars(NOW + timedelta(minutes=5))
    assert len(channel.sent) == 1 and "<@1>: +10 points" in channel.sent[0]


async def test_the_three_stars_go_to_the_books_under_its_former_name(env, db):
    """vezina-ftg: until /setup renames the channel, the Three Stars are posted
    in it under its former name."""
    [former] = names.FORMER_NAMES[names.THE_BOOKS]
    channel = stars_guild(env, name=former)
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")), user_id=1, stake=10)
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    await env.cog.post_three_stars(NOW)
    assert len(channel.sent) == 1
    assert await stars_rows(db) == [("2026-12-26", "78:5000")]


async def test_the_three_stars_wait_for_the_day_to_end(env, db):
    channel = stars_guild(env)
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    await env.cog.post_three_stars(datetime(2026, 12, 27, 4, 59, tzinfo=UTC))  # 11:59 PM Sat
    assert channel.sent == []
    assert await stars_rows(db) == [("2026-12-25", None)]  # Friday: no bets, no post
    await env.cog.post_three_stars(datetime(2026, 12, 27, 5, tzinfo=UTC))
    assert len(channel.sent) == 1


async def test_open_bets_hold_the_three_stars_until_noon_then_say_so(env, db):
    channel = stars_guild(env)
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    await bet(db, leg(B, Selection(MONEYLINE, "COL")), user_id=2)  # B not final yet
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    await env.cog.post_three_stars(NOON - timedelta(seconds=1))
    assert channel.sent == []
    await env.cog.post_three_stars(NOON)
    assert channel.sent == [
        "**Three Stars: Sat Dec 26**\n"
        "The day's biggest betting winners, by profit:\n"
        "⭐⭐⭐ <@1>: +10 points · best bet: game bet, paid 20\n"
        "1 bet of the day is still open and isn't counted."
    ]


async def test_a_failed_three_stars_post_is_tried_again_until_the_next_day_ends(env, db, caplog):
    channel = stars_guild(env)
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    original = channel.send
    channel.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "down"))
    await env.cog.post_three_stars(NOW)
    assert await stars_rows(db) == [] and "couldn't post the Three Stars" in caplog.text
    channel.send = original
    await env.cog.post_three_stars(NOW + timedelta(minutes=5))
    assert len(channel.sent) == 1 and len(await stars_rows(db)) == 1


async def test_a_day_not_posted_by_the_next_days_end_is_dropped(env, db):
    channel = stars_guild(env)
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")))
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    await env.cog.post_three_stars(datetime(2026, 12, 28, 5, tzinfo=UTC))  # Monday: too late
    assert channel.sent == []
    assert await stars_rows(db) == [("2026-12-27", None)]  # Sunday, without bets


async def test_no_three_stars_when_nobody_won_and_the_day_is_done(env, db):
    channel = stars_guild(env)
    await bet(db, leg(A, Selection(MONEYLINE, "BOS")))
    await bet(db, leg(B, Selection(MONEYLINE, "COL")), user_id=2)
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    await env.cog.post_three_stars(NOON)  # the winner-to-be's bet still open
    assert channel.sent == []
    assert await stars_rows(db) == [("2026-12-26", None)]
    env.results[B] = landing(B, 4, 3)
    await env.cog.sweep(NOON)
    await env.cog.post_three_stars(NOON + timedelta(minutes=5))
    assert channel.sent == []  # decided at noon: never posted later


async def test_no_three_stars_without_bets(env):
    channel = stars_guild(env)
    await env.cog.post_three_stars(NOW)
    assert channel.sent == []


async def test_members_who_left_are_no_star(env, db):
    channel = stars_guild(env, members=(2,))
    await bet(db, leg(A, Selection(MONEYLINE, "TOR"), 3000), user_id=1)
    await bet(db, leg(A, Selection(MONEYLINE, "TOR")), user_id=2)
    env.results[A] = landing(A, 2, 3)
    await env.cog.sweep(NOW)
    await env.cog.post_three_stars(NOW)
    assert channel.sent[0].splitlines()[2:] == [
        "⭐⭐⭐ <@2>: +10 points · best bet: game bet, paid 20"
    ]


@pytest.mark.parametrize("debug", [False, True])
async def test_example_game_bets_count_for_the_three_stars_only_with_debug(env, db, debug):
    env.bot.config = replace(env.bot.config, bot=replace(env.bot.config.bot, debug=debug))
    channel = stars_guild(env)
    example_leg = on_first_example(leg(A, Selection(MONEYLINE, "DEBUG")))
    on_example = await bet(db, example_leg, user_id=2)
    await parlays.grade_leg(db, on_example.id, 1, WON, at=NOW)
    await parlays.settle(db, on_example.id, at=NOW)
    await bet(db, example_leg, user_id=3)  # open: holds the day back only with debug
    await env.cog.post_three_stars(NOW)
    if debug:
        assert channel.sent == []
        await env.cog.post_three_stars(NOON)
        assert "<@2>" in channel.sent[0]
    else:
        assert await stars_rows(db) == [("2026-12-26", None)]


async def test_the_settlement_loop_posts_the_three_stars_after_its_sweep(env, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(env.cog, "sweep", AsyncMock(side_effect=lambda: calls.append("sweep")))
    monkeypatch.setattr(
        env.cog, "post_three_stars", AsyncMock(side_effect=lambda now: calls.append("stars"))
    )
    await env.cog.settle_loop.coro(env.cog)
    assert calls == ["sweep", "stars"]
