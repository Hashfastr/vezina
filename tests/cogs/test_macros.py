import io
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import httpx
import pytest

from tests.fakes import FakeChannel, fake_interaction, forbidden, http_error, member
from vezina.bot import Vezina
from vezina.cogs import macros as mod
from vezina.cogs.game_updates import CANT_DM, GameUpdates
from vezina.cogs.live import Live
from vezina.cogs.schedule import Schedule
from vezina.config import Config, ParlaysConfig
from vezina.exile import store as exile_store
from vezina.games import store
from vezina.games import updates as update_subs
from vezina.games.command_texts import (
    PERIOD_ELSEWHERE,
    SCORE_ELSEWHERE,
    TV_ELSEWHERE,
    UPDATES_ELSEWHERE,
)
from vezina.games.lifecycle import State
from vezina.macros.table import CANT_RETRACT, DEPRECATED, USE_NEXTGAME, USE_REPORT
from vezina.nhl.models import PlayByPlay, ScheduledGame
from vezina.services.cooldowns import COOLDOWN_SECONDS
from vezina.services.text import NHL_DOWN

NOW = datetime(2026, 11, 21, 18, tzinfo=UTC)
GAME = 1
GAME_CHANNEL = 999
OTHER_CHANNEL = 123
TITLE = "Edmonton Oilers @ Carolina Hurricanes"


def build(db, nhl_fixture, *, betting: bool = True) -> SimpleNamespace:
    """The Macros cog with the real Live, Schedule and GameUpdates cogs, and
    stand-ins for Stocks and (with `betting`) Parlays."""
    cogs: dict[str, Any] = {}
    nhl = SimpleNamespace(
        play_by_play=AsyncMock(return_value=PlayByPlay.from_api(nhl_fixture("pbp_final"))),
        landing=AsyncMock(return_value=nhl_fixture("landing_pre")),
    )
    bot = SimpleNamespace(
        db=db,
        nhl=nhl,
        config=Config(parlays=ParlaysConfig(enabled=betting)),
        get_cog=cogs.get,
        add_dynamic_items=MagicMock(),
        remove_dynamic_items=MagicMock(),
    )
    vezina = cast(Vezina, bot)
    stocks = SimpleNamespace(
        leaderboard_embed=AsyncMock(return_value=discord.Embed(title="Leaderboard"))
    )
    parlays = SimpleNamespace(
        balance_answer=AsyncMock(return_value=discord.Embed(title="Your balance")),
        open_bets_embed=AsyncMock(return_value=discord.Embed(title="Your open bets")),
        history_embed=AsyncMock(return_value=discord.Embed(title="Your betting history")),
        open_panel=AsyncMock(),
    )
    cogs.update(
        Live=Live(vezina), Schedule=Schedule(vezina), GameUpdates=GameUpdates(vezina), Stocks=stocks
    )
    if betting:
        cogs["Parlays"] = parlays
    cog = mod.Macros(vezina)
    cogs[mod.COG_NAME] = cog
    return SimpleNamespace(cog=cog, bot=bot, nhl=nhl, stocks=stocks, parlays=parlays)


@pytest.fixture
async def env(db, nhl_fixture):
    await store.upsert(db, ScheduledGame(GAME, "EDM", "CAR", NOW, "LIVE"))
    await store.update(db, GAME, state=State.LIVE, text_channel_id=GAME_CHANNEL)
    return build(db, nhl_fixture)


def author(uid: int = 10, *roles: str, fail: Exception | None = None) -> Any:
    return member(uid, *roles, send=AsyncMock(side_effect=fail))


def message(content: str, *, by: Any = None, channel_id: int = OTHER_CHANNEL, **attrs: Any) -> Any:
    attrs = {"guild": SimpleNamespace(id=5), "webhook_id": None, "created_at": NOW, **attrs}
    return SimpleNamespace(
        id=77,
        content=content,
        author=by or author(),
        channel=FakeChannel(cid=channel_id, no_pings=True),
        **attrs,
    )


async def say(env, content: str, **kwargs: Any) -> Any:
    msg = message(content, **kwargs)
    await env.cog.on_clean_message(msg)
    return msg


def replies(msg) -> list[Any]:
    """What the bot answered: each reply's text, or its embed."""
    return [
        text if text is not None else sent.embed
        for text, sent in zip(msg.channel.sent, msg.channel.messages.values(), strict=True)
    ]


# --- who and what runs a macro ---------------------------------------------------


async def test_a_reply_answers_the_message_without_pinging(env):
    msg = await say(env, "!report")
    assert replies(msg) == [USE_REPORT]
    reference, _ = msg.channel.replies[0]
    assert (reference.message_id, reference.channel_id, reference.guild_id) == (77, 123, 5)
    assert reference.fail_if_not_exists is True  # FakeChannel(no_pings) checked the mentions


async def test_macros_listen_only_to_messages_moderation_left_up(env):
    """Not on_message (a removed message must run nothing) nor edits."""
    assert [name for name, _ in env.cog.get_listeners()] == ["on_clean_message"]


async def test_no_reply_once_the_message_is_gone(env, caplog):
    """Removed while the answer was built (an NHL fetch, a DM, a later flag)."""
    gone = discord.HTTPException(
        MagicMock(status=400),
        {
            "code": mod.INVALID_FORM_BODY,
            "message": "Invalid Form Body",
            "errors": {
                "message_reference": {
                    "_errors": [
                        {"code": "MESSAGE_REFERENCE_UNKNOWN_MESSAGE", "message": "Unknown message"}
                    ]
                }
            },
        },
    )
    msg = message("!report")
    msg.channel.send = AsyncMock(side_effect=gone)
    caplog.set_level(logging.DEBUG, logger=mod.__name__)
    await env.cog.on_clean_message(msg)
    assert [r.levelno for r in caplog.records if r.name == mod.__name__] == [logging.DEBUG]
    assert "macro message 77 is gone; reply skipped" in caplog.text


async def test_the_rest_of_the_message_and_its_case_are_ignored(env):
    msg = await say(env, "!NextGame CHI tonight?")
    assert replies(msg) == [USE_NEXTGAME]


@pytest.mark.parametrize(
    "attrs",
    [
        {"guild": None},
        {"webhook_id": 5},
        {"by": member(10, bot=True)},
    ],
    ids=["dm", "webhook", "bot"],
)
async def test_only_members_in_the_server_run_macros(env, attrs):
    msg = await say(env, "!report", **attrs)
    assert replies(msg) == []


async def test_ordinary_messages_get_nothing(env):
    for text in ("report him", "hey !report", "!reports", ""):
        assert replies(await say(env, text)) == []


async def test_exiled_members_run_no_macro(env, db):
    assert replies(await say(env, "!report", by=author(10, "Exiled"))) == []
    await exile_store.add(db, 11, "spam", None)
    assert replies(await say(env, "!report", by=author(11))) == []
    assert replies(await say(env, "!report", by=author(12))) == [USE_REPORT]


async def test_one_macro_per_member_per_cooldown_then_silence(env):
    first = author(10)
    assert replies(await say(env, "!report", by=first)) == [USE_REPORT]
    assert replies(await say(env, "!nextgame", by=first)) == []  # ignored, no reply
    assert replies(await say(env, "!report", by=author(20), channel_id=456)) == [USE_REPORT]
    later = NOW + timedelta(seconds=COOLDOWN_SECONDS)
    assert replies(await say(env, "!nextgame", by=first, created_at=later)) == [USE_NEXTGAME]


async def test_a_failing_macro_is_logged_not_raised(env, caplog):
    env.stocks.leaderboard_embed.side_effect = RuntimeError("boom")
    msg = await say(env, "!leaderboard")
    assert replies(msg) == []
    assert "macro !leaderboard in channel 123 failed" in caplog.text


async def test_a_refused_reply_is_only_logged(env, caplog):
    msg = message("!report")
    msg.channel.send = AsyncMock(side_effect=forbidden())
    await env.cog.on_clean_message(msg)
    assert "macro reply in channel 123 failed" in caplog.text


# --- set replies ---------------------------------------------------------------


@pytest.mark.parametrize("word", ["!allin", "!doubledown", "!rbet"])
async def test_deprecated_bet_commands_point_to_bet(env, word):
    assert replies(await say(env, f"{word} 500")) == [DEPRECATED]


async def test_retractbet_says_bets_stay(env):
    assert replies(await say(env, "!retractbet 12")) == [CANT_RETRACT]


async def test_report_and_nextgame_point_to_their_commands(env):
    assert replies(await say(env, "!report @someone spam", by=author(1))) == [USE_REPORT]
    assert replies(await say(env, "!nextgame CHI", by=author(2))) == [USE_NEXTGAME]


@pytest.mark.parametrize(
    "word", ["!bet", "!bal", "!balance", "!bets", "!placedbets", "!bethistory", "!allin", "!rbet"]
)
async def test_betting_macros_are_ordinary_text_with_betting_off(db, nhl_fixture, word):
    env = build(db, nhl_fixture, betting=False)
    assert replies(await say(env, word)) == []


async def test_other_macros_work_with_betting_off(db, nhl_fixture):
    env = build(db, nhl_fixture, betting=False)
    assert replies(await say(env, "!report")) == [USE_REPORT]


# --- game channel macros -----------------------------------------------------------


@pytest.mark.parametrize(
    ("word", "elsewhere"),
    [
        ("!period", PERIOD_ELSEWHERE),
        ("!score", SCORE_ELSEWHERE),
        ("!tv", TV_ELSEWHERE),
        ("!scoreupdates", UPDATES_ELSEWHERE),
    ],
)
async def test_game_macros_elsewhere_point_to_game_channels(env, word, elsewhere):
    assert replies(await say(env, word)) == [elsewhere]
    env.nhl.play_by_play.assert_not_awaited()


async def test_period_answers_in_the_game_channel_paced_per_channel(env):
    msg = await say(env, "!period", channel_id=GAME_CHANNEL)
    env.nhl.play_by_play.assert_awaited_once_with(GAME)
    [embed] = replies(msg)
    assert embed.description == "Final"  # /period's status embed
    again = await say(env, "!period", channel_id=GAME_CHANNEL, by=author(20))
    assert replies(again) == []  # paced: no public refusal either
    env.nhl.play_by_play.assert_awaited_once()


async def test_period_after_a_period_command_is_silent(env):
    """/period's own per-channel pacing (Live.period_too_soon) is shared, silently."""
    live = env.bot.get_cog("Live")
    assert live.period_too_soon(GAME_CHANNEL) is None  # someone ran /period
    assert replies(await say(env, "!period", channel_id=GAME_CHANNEL)) == []
    env.nhl.play_by_play.assert_not_awaited()


@pytest.mark.parametrize(
    ("word", "channel_id"),
    [
        ("!score", GAME_CHANNEL),
        ("!tv", GAME_CHANNEL),
        ("!period", OTHER_CHANNEL),
        ("!leaderboard", OTHER_CHANNEL),
        ("!bet", OTHER_CHANNEL),
        ("!allin", OTHER_CHANNEL),
        ("!report", OTHER_CHANNEL),
    ],
)
async def test_public_answers_are_paced_per_channel_and_macro(env, word, channel_id):
    """Many members typing !score at a goal get one answer, not one each."""
    assert len(replies(await say(env, word, by=author(1), channel_id=channel_id))) == 1
    assert replies(await say(env, word, by=author(2), channel_id=channel_id)) == []
    assert len(replies(await say(env, word, by=author(3), channel_id=456))) == 1  # other channel
    later = NOW + mod.PUBLIC_PACING
    again = await say(env, word, by=author(4), channel_id=channel_id, created_at=later)
    assert len(replies(again)) == 1


async def test_a_paced_macro_does_not_cost_the_members_cooldown(env):
    assert replies(await say(env, "!report", by=author(1))) == [USE_REPORT]
    assert replies(await say(env, "!report", by=author(2))) == []  # paced
    assert replies(await say(env, "!nextgame", by=author(2))) == [USE_NEXTGAME]
    assert replies(await say(env, "!rbet", by=author(3))) == [DEPRECATED]  # another macro


@pytest.mark.parametrize("word", ["!bal", "!bets", "!bethistory"])
async def test_personal_macros_are_not_paced(env, word):
    for uid in (1, 2):
        fan = author(uid)
        assert len(replies(await say(env, word, by=fan))) == 1
        fan.send.assert_awaited_once()


@pytest.mark.parametrize("word", ["!updates", "!update", "!UPDATES"])
async def test_updates_aliases_work_like_scoreupdates(env, db, word):
    fan = author(10)
    msg = await say(env, word, channel_id=GAME_CHANNEL, by=fan)
    assert await update_subs.subscribers(db, GAME) == [10]
    assert len(replies(msg)) == 1


async def test_scoreupdates_is_not_paced(env, db):
    for uid in (1, 2):
        await say(env, "!scoreupdates", channel_id=GAME_CHANNEL, by=author(uid))
    assert await update_subs.subscribers(db, GAME) == [1, 2]


async def test_period_when_the_nhl_is_down(env):
    env.nhl.play_by_play.side_effect = httpx.HTTPError("down")
    msg = await say(env, "!period", channel_id=GAME_CHANNEL)
    assert replies(msg) == [NHL_DOWN]


async def test_score_answers_with_a_spoiler_image(env):
    """/score's image, but blurred until each reader clicks it: no score in
    the reply's text, embed or alt text."""
    msg = await say(env, "!score", channel_id=GAME_CHANNEL)
    [sent] = msg.channel.messages.values()
    assert msg.channel.sent == [None] and sent.embed is None
    assert sent.file.filename == "SPOILER_score.png" and sent.file.spoiler
    assert sent.file.description == mod.SCORE_ALT == "Score (spoiler)"
    assert sent.file.fp.getvalue().startswith(b"\x89PNG")


async def test_score_spoiler_text_when_the_image_fails(env, monkeypatch):
    """An embed can't be a spoiler: the score text goes inside spoiler bars."""
    from vezina.cogs import live as live_mod

    def broken(card, *_):
        raise ValueError("bad font")

    monkeypatch.setattr(live_mod, "render_score", broken)
    msg = await say(env, "!score", channel_id=GAME_CHANNEL)
    [text] = replies(msg)
    assert text.startswith("||EDM 4 - 7 CAR\n") and text.endswith("||")
    assert text.count("||") == 2


async def test_score_when_the_nhl_is_down(env):
    env.nhl.play_by_play.side_effect = httpx.HTTPError("down")
    assert replies(await say(env, "!score", channel_id=GAME_CHANNEL)) == [NHL_DOWN]


async def test_tv_answers_in_the_game_channel(env):
    msg = await say(env, "!tv", channel_id=GAME_CHANNEL)
    env.nhl.landing.assert_awaited_once_with(GAME, cached=True)
    [embed] = replies(msg)
    assert embed.title == f"📺 Where to watch {TITLE}"


async def test_scoreupdates_turns_the_dm_updates_on_then_off(env, db):
    fan = author(10)
    msg = await say(env, "!scoreupdates", channel_id=GAME_CHANNEL, by=fan)
    assert fan.send.await_args.args[0].startswith(f"You'll get the {TITLE} goals")
    assert replies(msg) == [
        f"Updates for {TITLE} are on: check your DMs. Run `/updates` here again to stop them."
    ]
    assert await update_subs.subscribers(db, GAME) == [10]
    later = NOW + timedelta(seconds=COOLDOWN_SECONDS)
    msg = await say(env, "!scoreupdates", channel_id=GAME_CHANNEL, by=fan, created_at=later)
    assert replies(msg) == [
        f"Updates for {TITLE} stopped. Run `/updates` here again to restart them."
    ]
    assert await update_subs.subscribers(db, GAME) == []


async def test_scoreupdates_with_closed_dms_says_so(env, db):
    msg = await say(env, "!scoreupdates", channel_id=GAME_CHANNEL, by=author(10, fail=forbidden()))
    assert replies(msg) == [CANT_DM]
    assert await update_subs.subscribers(db, GAME) == []


# --- !leaderboard ----------------------------------------------------------------


async def test_leaderboard_answers_in_the_channel(env):
    [embed] = replies(await say(env, "!leaderboard"))
    assert embed.title == "Leaderboard"


async def test_leaderboard_when_the_nhl_is_down(env):
    env.stocks.leaderboard_embed.side_effect = httpx.HTTPError("down")
    assert replies(await say(env, "!leaderboard")) == [NHL_DOWN]


# --- betting by DM ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("word", "method", "title", "sent"),
    [
        ("!bal", "balance_answer", "Your balance", "Sent you your balance by DM."),
        ("!balance", "balance_answer", "Your balance", "Sent you your balance by DM."),
        ("!bets", "open_bets_embed", "Your open bets", "Sent you your open bets by DM."),
        ("!placedbets", "open_bets_embed", "Your open bets", "Sent you your open bets by DM."),
        (
            "!bethistory",
            "history_embed",
            "Your betting history",
            "Sent you your betting history by DM.",
        ),
    ],
)
async def test_betting_answers_come_by_dm(env, word, method, title, sent):
    fan = author(10)
    msg = await say(env, word, by=fan)
    called = getattr(env.parlays, method)
    assert called.await_args.args[0] is fan
    assert called.await_args.kwargs == {"public": False}  # "Your ...", as /balance public:False
    if method == "history_embed":
        assert called.await_args.args[1] == 1  # the newest page
    assert fan.send.await_args.kwargs["embed"].title == title
    assert replies(msg) == [sent]


async def test_balance_by_dm_comes_with_its_chart(env):
    chart = discord.File(io.BytesIO(b"png"), filename="balance.png")
    env.parlays.balance_answer.return_value = (discord.Embed(title="Your balance"), chart)
    author_ = author(10)
    await say(env, "!balance", by=author_)
    sent = author_.send.await_args.kwargs
    assert sent["embed"].title == "Your balance" and sent["file"] is chart


async def test_a_balance_refusal_comes_by_dm_too(env):
    env.parlays.balance_answer.return_value = "Couldn't reach the NHL; try again."
    fan = author(10)
    msg = await say(env, "!bal", by=fan)
    assert fan.send.await_args.args == ("Couldn't reach the NHL; try again.",)
    assert replies(msg) == ["Sent you your balance by DM."]


@pytest.mark.parametrize(
    ("word", "command"), [("!bal", "/balance"), ("!bets", "/bets"), ("!bethistory", "/bet-history")]
)
async def test_closed_dms_point_to_the_slash_command(env, word, command):
    msg = await say(env, word, by=author(10, fail=forbidden()))
    assert replies(msg) == [
        f"I can't DM you: your DMs are closed. Use `{command}` instead (only you see it)."
    ]


async def test_a_failed_dm_points_to_the_slash_command(env):
    msg = await say(env, "!balance", by=author(10, fail=http_error()))
    assert replies(msg) == ["Couldn't DM you right now. Use `/balance` instead (only you see it)."]


# --- !bet and its button -----------------------------------------------------------


async def test_bet_replies_with_the_bet_slip_button(env):
    msg = await say(env, "!bet 50 on CHI")
    assert replies(msg) == [mod.BET_PROMPT]
    [view] = [m.view for m in msg.channel.messages.values()]
    assert view.timeout is None
    [button] = view.children
    assert isinstance(button, mod.OpenBetSlipButton)
    assert button.item.custom_id == mod.BET_BUTTON_ID
    assert button.item.label == "Open my bet slip"
    env.parlays.open_panel.assert_not_awaited()  # only a click opens a panel


async def test_the_button_is_registered_while_the_cog_is_loaded(env):
    await env.cog.cog_load()
    env.bot.add_dynamic_items.assert_called_once_with(mod.OpenBetSlipButton)
    await env.cog.cog_unload()
    env.bot.remove_dynamic_items.assert_called_once_with(mod.OpenBetSlipButton)


async def test_the_button_matches_its_custom_id_only():
    template = mod.OpenBetSlipButton.__discord_ui_compiled_template__
    assert template.fullmatch(mod.BET_BUTTON_ID)
    assert not template.fullmatch("macro:betx")


def click(env, uid: int = 10, at: datetime = NOW) -> Any:
    return fake_interaction(client=env.bot, user=member(uid), created_at=at)


async def test_a_click_opens_the_clickers_own_panel(env):
    inter = click(env, 30)  # not who typed !bet: anyone gets their own
    await mod.OpenBetSlipButton().callback(inter)
    env.parlays.open_panel.assert_awaited_once_with(inter)


async def test_clicks_are_paced_per_member(env):
    button = mod.OpenBetSlipButton()
    await button.callback(click(env))
    again = click(env, at=NOW + timedelta(seconds=1))
    await button.callback(again)
    assert again.sent == [("Slow down: you can use that again in 14s.", {"ephemeral": True})]
    await button.callback(click(env, 20, at=NOW + timedelta(seconds=1)))
    assert env.parlays.open_panel.await_count == 2


async def test_a_click_with_betting_off_says_so(db, nhl_fixture):
    env = build(db, nhl_fixture, betting=False)
    inter = click(env)
    await mod.OpenBetSlipButton().callback(inter)
    assert inter.sent == [(mod.BETTING_OFF, {"ephemeral": True})]


async def test_a_failed_panel_is_logged_and_the_member_told(env, caplog):
    env.parlays.open_panel.side_effect = RuntimeError("boom")
    inter = click(env)
    await mod.OpenBetSlipButton().callback(inter)
    assert inter.sent == [(mod.PANEL_FAILED, {"ephemeral": True})]
    assert "opening the bet slip of 10 from !bet failed" in caplog.text
