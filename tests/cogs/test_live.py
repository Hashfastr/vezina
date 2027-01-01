from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_interaction, not_found
from vezina.bot import Vezina
from vezina.cogs import live as live_mod
from vezina.config import Config
from vezina.games import store
from vezina.games.command_texts import SCORE_ELSEWHERE
from vezina.games.store import GameRow
from vezina.nhl.models import PlayByPlay, ScheduledGame
from vezina.services.text import NHL_DOWN

START = datetime(2026, 11, 22, tzinfo=UTC)


async def get_row(db, game_id: int) -> GameRow:
    row = await store.get(db, game_id)
    assert row is not None
    return row


@pytest.fixture
def pbp(nhl_fixture):
    return PlayByPlay.from_api(nhl_fixture("pbp_final"))


@pytest.fixture
async def env(db, monkeypatch):
    games = SimpleNamespace()
    bot = SimpleNamespace(config=Config(), db=db, get_cog={"Games": games}.get, guilds=[])
    send = AsyncMock(return_value=SimpleNamespace(id=5000))
    edit = AsyncMock()
    monkeypatch.setattr(live_mod, "send_webhook", send)
    monkeypatch.setattr(live_mod, "edit_webhook_message", edit)
    cards = MagicMock()  # end-of-period cards: drawn in the background, tested on their own
    monkeypatch.setattr(live_mod.Live, "start_period_card", cards)
    await store.upsert(db, ScheduledGame(1, "EDM", "CAR", START, "LIVE"))
    await store.update(db, 1, webhook_url="https://hook/1")
    return SimpleNamespace(
        cog=live_mod.Live(cast(Vezina, bot)), games=games, send=send, edit=edit, db=db, cards=cards
    )


async def last(db):
    return (await get_row(db, 1)).last_sort_order


async def resume_from(db, sort_order, pbp=None):
    """Game 1 with its cursor at `sort_order`; with `pbp`, the feed's goals up to
    the cursor were posted (as in a real game: the cursor never passes an
    unposted goal, see events.missed)."""
    from vezina.games import live_posts
    from vezina.games.events import Goal, tracked
    from vezina.games.live_posts import LivePost

    await store.save_sort_order(db, 1, sort_order)
    goals = [e for e in tracked(pbp, sort_order) if isinstance(e, Goal)] if pbp else []
    for n, goal in enumerate(goals):
        await live_posts.save(db, 1, goal.fingerprint, LivePost(100 + n, goal.signature, None))
    return await get_row(db, 1)


async def test_handler_posts_and_persists(env, pbp):
    await env.db.execute(
        "INSERT INTO team_gifs (team, event, url) VALUES ('CAR', 'win', 'https://gif/car-win')"
    )
    await env.cog.handle(await resume_from(env.db, 700, pbp), pbp)
    # 713, 773, 783 power plays; 804 goal; 839 game end. The 3rd's end (835)
    # ends the game: not posted, the game summary takes its place
    assert env.send.await_count == 5
    assert env.send.await_args_list[0].args[1] == "https://hook/1"
    embeds = [c.kwargs["embed"] for c in env.send.await_args_list]
    assert embeds[3].description.startswith("### 🚨 CAR PP GOAL! 🚨")
    assert embeds[3].image.url == "attachment://goal.gif"  # built-in default, uploaded
    assert env.send.await_args_list[3].kwargs["file"].filename == "goal.gif"
    assert not any((e.title or "").startswith("End of") for e in embeds)
    env.cards.assert_not_called()
    assert embeds[-1].description.startswith("### 🚨 CAR WIN! 🚨")
    assert embeds[-1].image.url == "https://gif/car-win"
    assert await last(env.db) == pbp.plays[-1].sort_order

    env.send.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), pbp)
    env.send.assert_not_awaited()


async def test_a_period_end_mid_game_is_posted_and_gets_its_card(env, pbp):
    import dataclasses

    upto = dataclasses.replace(pbp, plays=tuple(p for p in pbp.plays if p.sort_order <= 550))
    await env.cog.handle(await resume_from(env.db, 540, pbp), upto)
    titles = [c.kwargs["embed"].title for c in env.send.await_args_list]
    assert titles[-1] == "End of 2nd"
    (row, period_end, message_id), _ = env.cards.call_args
    assert (row.game_id, period_end.period, message_id) == (1, 2, 5000)


async def test_failed_post_stops_advancing(env, pbp):
    env.send.side_effect = [None, None, RuntimeError("discord down")]
    await env.cog.handle(await resume_from(env.db, 700, pbp), pbp)
    assert await last(env.db) == 773  # 713 and 773 posted; 783 failed

    env.send.side_effect = None
    env.send.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), pbp)
    assert env.send.await_count == 3  # resumes at 783 (783, 804, 839), nothing repeated


async def test_catch_up_posts_summary_and_goals(env, pbp):
    await env.cog.handle(await get_row(env.db, 1), pbp)
    embeds = [c.kwargs["embed"] for c in env.send.await_args_list]
    assert embeds[0].title == "⏩ Catching up"
    assert len(embeds) == 1 + 11 + 1
    assert "CAR WIN!" in embeds[-1].description
    assert await last(env.db) == pbp.plays[-1].sort_order


def _with_goal(pbp, sort_order, **details):
    """pbp where the goal at `sort_order` has extra/changed details (and maybe a new order)."""
    import dataclasses

    new_order = details.pop("new_sort_order", sort_order)
    plays = []
    for p in pbp.plays:
        if p.sort_order == sort_order:
            p = dataclasses.replace(p, sort_order=new_order, details={**p.details, **details})
        plays.append(p)
    plays.sort(key=lambda p: p.sort_order)
    return dataclasses.replace(pbp, plays=tuple(plays))


def _unassisted(pbp, sort_order):
    return _with_goal(pbp, sort_order, assist1PlayerId=None, assist2PlayerId=None)


async def test_goal_tracked_and_edited_when_assists_arrive(env, pbp):
    early = _unassisted(pbp, 804)
    await env.cog.handle(await resume_from(env.db, 800, early), early)
    (goal_call,) = [
        c for c in env.send.await_args_list if "GOAL" in (c.kwargs["embed"].description or "")
    ]
    assert goal_call.kwargs["wait"] is True
    assert goal_call.kwargs["embed"].fields[0].value == "Unassisted"

    env.send.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), pbp)
    env.send.assert_not_awaited()  # never reposted
    env.edit.assert_awaited_once()
    args, kwargs = env.edit.await_args
    assert args[1:] == ("https://hook/1", 5000)
    assert kwargs["embed"].fields[0].value != "Unassisted"
    assert kwargs["embed"].image.url == "attachment://goal.gif"  # keeps its GIF
    assert kwargs["file"].filename == "goal.gif"  # re-attached

    env.edit.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), pbp)
    env.edit.assert_not_awaited()  # unchanged: no further edits


async def test_republished_goal_with_new_sort_order_is_edited_not_reposted(env, pbp):
    await env.cog.handle(await resume_from(env.db, 800), _unassisted(pbp, 804))
    env.send.reset_mock()
    moved = _with_goal(pbp, 804, new_sort_order=838)
    await store.save_sort_order(env.db, 1, 836)
    await env.cog.handle(await get_row(env.db, 1), moved)
    texts = [c.kwargs["embed"].description or "" for c in env.send.await_args_list]
    assert not any("GOAL" in t for t in texts)
    env.edit.assert_awaited_once()


async def test_goal_held_twice_in_the_feed_is_edited_once_not_every_poll(env, pbp):
    """D2: the NHL keeps an old copy of a goal (no assists) next to its republish
    (with them). The message shows the republish, edited once; it doesn't flip
    between the two copies every poll, re-uploading the GIF each time."""
    import dataclasses

    early = _unassisted(pbp, 804)
    await env.cog.handle(await resume_from(env.db, 800), early)
    old_copy = next(p for p in early.plays if p.sort_order == 804)
    moved = _with_goal(pbp, 804, new_sort_order=838)
    plays = tuple(sorted((*moved.plays, old_copy), key=lambda p: p.sort_order))
    both = dataclasses.replace(moved, plays=plays)
    env.send.reset_mock()
    for _ in range(3):
        await env.cog.handle(await get_row(env.db, 1), both)
    env.send.assert_not_awaited()
    env.edit.assert_awaited_once()
    assert env.edit.await_args.kwargs["embed"].fields[0].value != "Unassisted"


async def test_deleted_goal_message_is_forgotten(env, pbp):
    import discord

    await env.cog.handle(await resume_from(env.db, 800), _unassisted(pbp, 804))
    gone = discord.NotFound(cast(Any, SimpleNamespace(status=404, reason="x")), "gone")
    env.edit.side_effect = gone
    await env.cog.handle(await get_row(env.db, 1), pbp)
    env.edit.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), pbp)
    env.edit.assert_not_awaited()


async def test_failed_edit_of_a_republished_goal_does_not_hold_later_events(env, pbp):
    """The edit of a republished goal failing (not a 404) must not stall the game:
    later events still post, and refresh_posts retries the edit."""
    import dataclasses

    early = _unassisted(pbp, 804)
    upto = dataclasses.replace(early, plays=tuple(p for p in early.plays if p.sort_order <= 804))
    await env.cog.handle(await resume_from(env.db, 800), upto)
    assert await last(env.db) == 804
    env.send.reset_mock()
    error = discord.HTTPException(cast(Any, SimpleNamespace(status=500, reason="x")), "down")
    env.edit.side_effect = error
    moved = _with_goal(pbp, 804, new_sort_order=806)  # republished, with its assists
    await env.cog.handle(await get_row(env.db, 1), moved)
    assert env.send.await_count == 1  # 839 game end (835 ends the game: not posted)
    assert await last(env.db) == pbp.plays[-1].sort_order

    env.edit.side_effect = None
    env.edit.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), moved)
    env.edit.assert_awaited_once()  # retried, now that the cursor is past it
    assert env.edit.await_args.kwargs["embed"].fields[0].value != "Unassisted"
    env.edit.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), moved)
    env.edit.assert_not_awaited()


async def test_webhook_deleted_mid_game_is_replaced_and_nothing_posts_twice(env, pbp):
    async def replace(row):
        await store.update(env.db, row.game_id, webhook_url="https://hook/2")
        return "https://hook/2"

    env.games.replace_webhook = AsyncMock(side_effect=replace)
    env.send.side_effect = [SimpleNamespace(id=1), SimpleNamespace(id=2), not_found()]
    await env.cog.handle(await resume_from(env.db, 700, pbp), pbp)
    assert await last(env.db) == 773  # 713 and 773 posted; 783 hit the deleted webhook
    env.games.replace_webhook.assert_awaited_once()
    assert (await get_row(env.db, 1)).webhook_url == "https://hook/2"

    env.send.side_effect = None
    env.send.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), pbp)
    # 783, 804, 839 through the new webhook; 713 and 773 not again
    assert env.send.await_count == 3
    assert {c.args[1] for c in env.send.await_args_list} == {"https://hook/2"}
    assert await last(env.db) == pbp.plays[-1].sort_order
    env.games.replace_webhook.assert_awaited_once()


async def test_webhook_and_channel_deleted_mid_game_stops_live_posts(env, pbp):
    async def channel_gone(row):
        await store.update(env.db, row.game_id, webhook_url=None)

    env.games.replace_webhook = AsyncMock(side_effect=channel_gone)
    env.send.side_effect = not_found()
    for _ in range(3):
        await env.cog.handle(await resume_from(env.db, 700, pbp), pbp)
    env.games.replace_webhook.assert_awaited_once()  # no new webhook every poll
    env.send.assert_awaited_once()


async def test_failed_webhook_replacement_retries_next_poll(env, pbp):
    env.games.replace_webhook = AsyncMock(side_effect=RuntimeError("discord down"))
    env.send.side_effect = not_found()
    await env.cog.handle(await resume_from(env.db, 700, pbp), pbp)  # logged, not raised
    await env.cog.handle(await get_row(env.db, 1), pbp)
    assert env.games.replace_webhook.await_count == 2
    assert await last(env.db) == 700


async def test_no_webhook_does_nothing(env, pbp):
    await store.update(env.db, 1, webhook_url=None)
    await env.cog.handle(await get_row(env.db, 1), pbp)
    env.send.assert_not_awaited()
    assert await last(env.db) == -1


async def invoke(command: Any, cog: Any, *args: Any) -> None:
    """Run a slash command's body (discord.py types `callback` as a union)."""
    await command.callback(cog, *args)


def set_channels(cog: live_mod.Live, channels: dict[int, Any]) -> None:
    cast(Any, cog.bot).get_channel = channels.get


def _interaction(channel_id=999):
    return fake_interaction(channel_id=channel_id)


async def test_period_command_outside_game_channel(db):
    cog = live_mod.Live(cast(Vezina, SimpleNamespace(db=db, nhl=SimpleNamespace())))
    inter = _interaction()
    await invoke(cog.period, cog, inter)
    assert "game channel" in inter.response.send_message.await_args.args[0]


async def test_period_command_by_channel(db, pbp):
    game = ScheduledGame(pbp.game_id, "EDM", "CAR", datetime(2026, 11, 21, tzinfo=UTC), "OFF")
    await store.upsert(db, game)
    await store.update(db, pbp.game_id, text_channel_id=999)
    nhl = SimpleNamespace(play_by_play=AsyncMock(return_value=pbp))
    cog = live_mod.Live(cast(Vezina, SimpleNamespace(db=db, nhl=nhl, config=Config())))
    inter = _interaction(999)
    await invoke(cog.period, cog, inter)
    nhl.play_by_play.assert_awaited_once_with(pbp.game_id)
    assert inter.followup.send.await_args.kwargs["embed"].description == "Final"


async def test_period_command_api_error(db):
    import httpx

    nhl = SimpleNamespace(play_by_play=AsyncMock(side_effect=httpx.HTTPError("down")))
    await store.upsert(
        db, ScheduledGame(42, "EDM", "CAR", datetime(2026, 11, 21, tzinfo=UTC), "LIVE")
    )
    await store.update(db, 42, text_channel_id=999)
    cog = live_mod.Live(cast(Vezina, SimpleNamespace(db=db, nhl=nhl, config=Config())))
    inter = _interaction(999)
    await invoke(cog.period, cog, inter)
    assert inter.followup.send.await_args.args[0] == NHL_DOWN


async def test_period_command_is_paced_per_member():
    """/period calls the NHL API: one use per member per cooldown, across channels."""
    from discord import app_commands

    command: Any = live_mod.Live.period
    now = datetime.now(UTC)
    first, second = (
        SimpleNamespace(user=SimpleNamespace(id=uid), created_at=now) for uid in (1, 2)
    )
    assert all([await check(first) for check in command.checks])
    assert all([await check(second) for check in command.checks])
    with pytest.raises(app_commands.CommandOnCooldown):
        for check in command.checks:
            await check(first)


def _with_updates(env) -> MagicMock:
    """A GameUpdates cog stand-in (cogs.game_updates) Live.mirror queues to."""
    updates = MagicMock()
    cast(Any, env.cog.bot).get_cog = {"Games": env.games, "GameUpdates": updates}.get
    return updates


async def test_new_posts_are_queued_for_dm_updates(env, pbp):
    """/updates: each new post is mirrored once, the game end marked final; a
    team's GIF link is kept, an uploaded GIF is linked from the posted message."""
    await env.db.execute(
        "INSERT INTO team_gifs (team, event, url) VALUES ('CAR', 'win', 'https://gif/car-win')"
    )
    updates = _with_updates(env)
    upload = SimpleNamespace(url="https://cdn/goal.gif")
    env.send.return_value = SimpleNamespace(id=5000, attachments=[upload])
    await env.cog.handle(await resume_from(env.db, 700, pbp), pbp)
    calls = updates.queue.call_args_list
    assert len(calls) == env.send.await_count == 5
    assert all(c.args[0].game_id == 1 for c in calls)
    assert [c.kwargs["final"] for c in calls] == [False] * 4 + [True]
    posted = [c.kwargs["embed"] for c in env.send.await_args_list]
    dms = [c.args[1] for c in calls]
    assert [e.to_dict().get("description") for e in dms] == [
        e.to_dict().get("description") for e in posted
    ]
    assert dms[3].image.url == "https://cdn/goal.gif"  # the upload, not re-sent
    assert dms[-1].image.url == "https://gif/car-win"

    updates.queue.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), pbp)  # nothing new: nothing mirrored
    updates.queue.assert_not_called()


async def test_a_failed_post_is_not_mirrored(env, pbp):
    updates = _with_updates(env)
    env.send.side_effect = RuntimeError("discord down")
    await env.cog.handle(await resume_from(env.db, 700, pbp), pbp)
    updates.queue.assert_not_called()


async def test_edits_of_posted_goals_are_not_mirrored(env, pbp):
    updates = _with_updates(env)
    early = _unassisted(pbp, 804)
    await env.cog.handle(await resume_from(env.db, 800, early), early)
    updates.queue.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), pbp)  # the assists arrive
    env.edit.assert_awaited_once()
    updates.queue.assert_not_called()
    updates.queue_note.assert_not_called()  # only a goal taken back is noted


async def test_a_failing_mirror_never_costs_the_post_its_save(env, pbp, caplog):
    """An unsaved post would be posted again by the next poll."""
    updates = _with_updates(env)
    updates.queue.side_effect = RuntimeError("queue broke")
    await env.cog.handle(await resume_from(env.db, 700, pbp), pbp)
    assert env.send.await_count == 5
    assert "queueing DM updates of game 1 failed" in caplog.text
    env.send.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), pbp)
    env.send.assert_not_awaited()  # all saved: nothing posted twice


async def test_an_overturned_goal_is_noted_to_dm_updates(env, pbp):
    import dataclasses

    updates = _with_updates(env)
    await env.cog.handle(await resume_from(env.db, 800), pbp)
    without = dataclasses.replace(pbp, plays=tuple(p for p in pbp.plays if p.sort_order != 804))
    for _ in range(live_mod.OVERTURN_POLLS):
        await env.cog.handle(await get_row(env.db, 1), without)
    updates.queue_note.assert_called_once()
    row, note = updates.queue_note.call_args.args
    assert row.game_id == 1
    assert note == (
        "❌ No goal: Alexander Nikishin's goal at 17:57 of the 3rd (EDM 4 - 7 CAR) was taken back."
    )


async def test_score_command_outside_game_channel(db):
    cog = live_mod.Live(cast(Vezina, SimpleNamespace(db=db, nhl=SimpleNamespace())))
    inter = _interaction()
    await invoke(cog.score, cog, inter)
    assert inter.response.send_message.await_args.args[0] == SCORE_ELSEWHERE
    assert inter.response.send_message.await_args.kwargs["ephemeral"] is True


async def test_score_command_draws_the_goals(db, pbp):
    game = ScheduledGame(pbp.game_id, "EDM", "CAR", datetime(2026, 11, 21, tzinfo=UTC), "OFF")
    await store.upsert(db, game)
    await store.update(db, pbp.game_id, text_channel_id=999)
    nhl = SimpleNamespace(play_by_play=AsyncMock(return_value=pbp))
    cog = live_mod.Live(cast(Vezina, SimpleNamespace(db=db, nhl=nhl, config=Config())))
    inter = _interaction(999)
    await invoke(cog.score, cog, inter)
    nhl.play_by_play.assert_awaited_once_with(pbp.game_id)
    assert inter.response.defer.await_args.kwargs["ephemeral"] is True
    file = inter.followup.send.await_args.kwargs["file"]  # the score drawn as an image
    assert file.filename == "score.png" and not file.spoiler
    assert file.description == "EDM 4 - 7 CAR, Final; 11 goals listed"  # alt text
    assert file.fp.read().startswith(b"\x89PNG")


async def test_score_command_falls_back_to_the_embed(db, pbp, monkeypatch):
    """An image that can't be drawn: /score answers with its text embed."""

    def broken(card, *_):
        raise ValueError("bad font")

    monkeypatch.setattr(live_mod, "render_score", broken)
    game = ScheduledGame(pbp.game_id, "EDM", "CAR", datetime(2026, 11, 21, tzinfo=UTC), "OFF")
    await store.upsert(db, game)
    await store.update(db, pbp.game_id, text_channel_id=999)
    nhl = SimpleNamespace(play_by_play=AsyncMock(return_value=pbp))
    cog = live_mod.Live(cast(Vezina, SimpleNamespace(db=db, nhl=nhl, config=Config())))
    inter = _interaction(999)
    await invoke(cog.score, cog, inter)
    embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.title == "EDM 4 - 7 CAR"
    assert embed.description.splitlines()[-1].endswith("· PP · EDM 4 - 7 CAR")


async def test_score_image_is_drawn_once_per_feed_state(db, pbp, monkeypatch):
    """A burst of /score and !score at a goal draws the image once; a changed
    feed draws it again; a forgotten game's image is dropped."""
    import dataclasses

    drawn = []

    def render(card, *_):
        drawn.append(card)
        return b"png"

    monkeypatch.setattr(live_mod, "render_score", render)
    nhl = SimpleNamespace(play_by_play=AsyncMock(return_value=pbp))
    cog = live_mod.Live(cast(Vezina, SimpleNamespace(db=db, nhl=nhl, config=Config())))
    first = await cog.score_answer(pbp.game_id)
    second = await cog.score_answer(pbp.game_id)
    assert not isinstance(first, str) and not isinstance(second, str)
    assert first.png == second.png == b"png" and len(drawn) == 1
    nhl.play_by_play.return_value = dataclasses.replace(
        pbp, home=dataclasses.replace(pbp.home, sog=pbp.home.sog + 1)
    )
    await cog.score_answer(pbp.game_id)
    assert len(drawn) == 2
    cog.forget(pbp.game_id)
    assert pbp.game_id not in cog.score_images


async def test_score_command_api_error(db):
    import httpx

    nhl = SimpleNamespace(play_by_play=AsyncMock(side_effect=httpx.HTTPError("down")))
    await store.upsert(
        db, ScheduledGame(42, "EDM", "CAR", datetime(2026, 11, 21, tzinfo=UTC), "LIVE")
    )
    await store.update(db, 42, text_channel_id=999)
    cog = live_mod.Live(cast(Vezina, SimpleNamespace(db=db, nhl=nhl, config=Config())))
    inter = _interaction(999)
    await invoke(cog.score, cog, inter)
    assert inter.followup.send.await_args.args[0] == NHL_DOWN


async def _final_game(db, game_id=7, webhook: str | None = "https://discord.com/api/webhooks/1/x"):
    game = ScheduledGame(game_id, "EDM", "CAR", datetime(2026, 11, 21, tzinfo=UTC), "OFF")
    await store.upsert(db, game)
    await store.update(
        db,
        game_id,
        state="final",
        webhook_url=webhook,
        final_at=datetime(2026, 11, 21, 21, 0, tzinfo=UTC),
    )


def _summary_cog(db, nhl_fixture, stars=True):
    import asyncio

    landing = nhl_fixture("landing_final")
    if not stars:
        landing["summary"]["threeStars"] = []
    nhl = SimpleNamespace(
        landing=AsyncMock(return_value=landing),
        boxscore=AsyncMock(return_value=nhl_fixture("boxscore_final")),
        play_by_play=AsyncMock(return_value=PlayByPlay.from_api(nhl_fixture("pbp_final"))),
        headshot=AsyncMock(return_value=_photo()),
    )
    games = SimpleNamespace(lock=asyncio.Lock())
    bot = SimpleNamespace(
        db=db, nhl=nhl, config=Config(), get_cog=lambda name: games, guilds=[], odds_db=None
    )
    return live_mod.Live(cast(Vezina, bot))


def _photo() -> bytes:
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGBA", (40, 40), (200, 200, 200, 255)).save(out, format="PNG")
    return out.getvalue()


SOON = datetime(2026, 11, 21, 21, 1, tzinfo=UTC)  # a minute after the final
LATE = datetime(2026, 11, 21, 21, 40, tzinfo=UTC)  # past the usual 30 min archive
GIVE_UP = datetime(2026, 11, 22, 0, 0, tzinfo=UTC)  # 180 min: summary_max_wait_minutes


async def test_post_summary_when_stars_out(db, nhl_fixture, monkeypatch):
    """Everything published: the end-of-game card, under a title (no score text)."""
    await _final_game(db)
    sent = AsyncMock()
    monkeypatch.setattr(live_mod, "send_webhook", sent)
    cog = _summary_cog(db, nhl_fixture)
    assert await cog.post_summary(7, now=SOON) is True
    kwargs = sent.await_args_list[-1].kwargs
    assert kwargs["embed"].title == "Game summary: EDM at CAR"
    assert kwargs["embed"].description is None
    assert kwargs["embed"].image.url == "attachment://final.png"
    assert kwargs["file"].filename == "final.png"
    assert await store.summary_pending(db) == []


async def test_post_summary_never_posts_an_incomplete_card(db, nhl_fixture, monkeypatch):
    """A goalie the feed can't read leaves the card incomplete (no loser's
    decision): it waits, however long, and past the max wait posts nothing."""
    await _final_game(db)
    sent = AsyncMock()
    monkeypatch.setattr(live_mod, "send_webhook", sent)
    cog = _summary_cog(db, nhl_fixture)
    box = nhl_fixture("boxscore_final")
    box["playerByGameStats"]["awayTeam"]["goalies"] = [None]
    cast(AsyncMock, cog.bot.nhl.boxscore).return_value = box
    assert await cog.post_summary(7, now=SOON) is False
    assert await cog.post_summary(7, now=LATE) is False  # still waiting: no text instead
    assert await store.summary_pending(db) == [7]
    assert await cog.post_summary(7, now=GIVE_UP) is True  # given up on
    sent.assert_not_awaited()  # nothing said at all
    assert await store.summary_pending(db) == []


async def test_post_summary_waits_for_stars(db, nhl_fixture, monkeypatch):
    await _final_game(db)
    sent = AsyncMock()
    monkeypatch.setattr(live_mod, "send_webhook", sent)
    cog = _summary_cog(db, nhl_fixture, stars=False)
    assert await cog.post_summary(7, now=SOON) is False
    assert await cog.post_summary(7, now=LATE) is False
    cast(AsyncMock, cog.bot.nhl.boxscore).assert_not_awaited()  # nothing to post without them
    assert await cog.post_summary(7, now=GIVE_UP) is True
    sent.assert_not_awaited()  # never "Not announced yet"


async def test_post_summary_skips_archived_and_gone_webhook(db, nhl_fixture, monkeypatch):
    import discord

    await _final_game(db)
    now = datetime(2026, 11, 21, 21, 1, tzinfo=UTC)
    gone = AsyncMock(
        side_effect=discord.NotFound(cast(Any, SimpleNamespace(status=404, reason="x")), "gone")
    )
    monkeypatch.setattr(live_mod, "send_webhook", gone)
    cog = _summary_cog(db, nhl_fixture)
    assert await cog.post_summary(7, now=now) is True  # webhook gone: give up, mark posted
    assert await store.summary_pending(db) == []

    await _final_game(db, 9)
    await store.update(db, 9, state="archived")
    assert await cog.post_summary(9, now=now) is False


async def test_post_summary_api_error_retries_later(db, nhl_fixture):
    import httpx

    await _final_game(db)
    cog = _summary_cog(db, nhl_fixture)
    cast(AsyncMock, cog.bot.nhl.landing).side_effect = httpx.HTTPError("down")
    assert await cog.post_summary(7, now=datetime(2026, 11, 21, 21, 1, tzinfo=UTC)) is False
    assert await store.summary_pending(db) == [7]


async def _topic_cog(db):
    """A Live cog with game 5 live in text channel 88 (no channels yet: set_channels)."""
    await store.upsert(db, ScheduledGame(5, "EDM", "CAR", START, "LIVE"))
    await store.update(db, 5, text_channel_id=88)
    bot = SimpleNamespace(db=db, config=Config(), get_channel={}.get, guilds=[])
    return live_mod.Live(cast(Vezina, bot))


def FakeText() -> Any:
    """A TextChannel stand-in recording the topics it is set to."""
    text = MagicMock(spec=discord.TextChannel)
    text.topics = []

    async def edit(*, topic, reason):
        text.topics.append(topic)

    text.edit.side_effect = edit
    return text


async def test_topic_shows_period_and_intermission_at_most_every_5_min(db, pbp):
    import dataclasses
    from datetime import timedelta

    from vezina.games import topic
    from vezina.nhl.models import GameClock

    text = FakeText()
    cog = await _topic_cog(db)
    set_channels(cog, {88: text})

    def tick(minutes, period, left, in_intermission=False):
        clock = GameClock(period, "REG", left, not in_intermission, in_intermission)
        cog.clock_texts[5] = topic.clock_text(dataclasses.replace(pbp, state="LIVE", clock=clock))
        return cog.tick_topics(now=START + timedelta(minutes=minutes))

    await tick(0, 1, "12:34")
    await tick(2, 1, "11:00")  # same text: no edit
    await tick(10, 1, "00:00")  # end of the 1st
    await tick(11, 1, "14:00", in_intermission=True)  # the NHL's intermission clock
    await tick(26, 1, "01:00", in_intermission=True)
    await tick(27, 2, "20:00")  # 17 min after the last edit
    assert text.topics == [
        "EDM at CAR · 🏒 1st period",
        "EDM at CAR · ⏱️ 1st intermission",  # one edit for the whole intermission
        "EDM at CAR · 🏒 2nd period",
    ]

    await store.update(db, 5, state="archived")
    await cog.tick_topics(now=START + timedelta(minutes=40))
    assert len(text.topics) == 3 and 5 not in cog.clock_texts


async def test_topic_spacing_counts_from_when_the_edit_finished(db, monkeypatch):
    from datetime import timedelta

    elapsed = [0.0]
    monkeypatch.setattr(live_mod, "monotonic", lambda: elapsed[0])

    text = FakeText()
    record = text.edit.side_effect

    async def slow_edit(**kwargs):
        elapsed[0] += 30  # e.g. a rate-limit wait inside channel.edit
        await record(**kwargs)

    text.edit.side_effect = slow_edit
    cog = await _topic_cog(db)
    set_channels(cog, {88: text})
    cog.clock_texts[5] = "🏒 1st period"
    await cog.tick_topics(now=START)
    cog.clock_texts[5] = "🏒 2nd period"
    await cog.tick_topics(now=START + timedelta(minutes=5))
    assert len(text.topics) == 1  # only 4:30 since the first edit landed
    await cog.tick_topics(now=START + timedelta(minutes=5, seconds=30))
    assert text.topics[-1] == "EDM at CAR · 🏒 2nd period"


async def test_live_tick_records_clock_for_topic(env, pbp):
    await env.cog.handle(await get_row(env.db, 1), pbp)
    assert env.cog.clock_texts[1] == "🏁 Final"


async def test_penalty_republished_with_details_then_offset(env, pbp):
    """Replays 2026020373: a bare "minor", republished under a new eventId and
    sortOrder as hooking, later cancelled by a coincidental penalty."""
    import dataclasses

    from vezina.nhl.models import Play

    player = next(iter(pbp.players))
    away, home = pbp.away.id, pbp.home.id

    def pen(order, team, desc):
        details = {"typeCode": "MIN", "descKey": desc, "duration": 2, "committedByPlayerId": player}
        return Play(order, "penalty", 2, "10:36", team, details)

    def feed(*plays):
        return dataclasses.replace(pbp, state="LIVE", plays=tuple(plays))

    generic = pen(437, away, "minor")
    await env.cog.handle(await resume_from(env.db, 400), feed(generic))
    (first,) = env.send.await_args_list
    assert first.kwargs["embed"].description.endswith("2 min minor (details to come)")
    assert first.kwargs["wait"] is True

    env.send.reset_mock()
    hooking = pen(440, away, "hooking")  # the NHL replaced the play
    await env.cog.handle(await get_row(env.db, 1), feed(hooking))
    env.send.assert_not_awaited()  # no duplicate
    env.edit.assert_awaited_once()
    assert env.edit.await_args.kwargs["embed"].description.endswith("2 min for hooking")

    env.edit.reset_mock()
    partner = pen(441, home, "roughing")
    await env.cog.handle(await get_row(env.db, 1), feed(hooking, partner))
    env.send.assert_not_awaited()
    assert env.edit.await_args.kwargs["embed"].title == "⚖️ No power play"
    assert env.edit.await_args.kwargs["drop_files"] is True

    env.edit.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), feed(hooking, partner))
    env.edit.assert_not_awaited()  # settled


async def test_goal_republished_with_corrected_time_is_edited(env, pbp):
    goal = next(p for p in pbp.plays if p.type == "goal")
    import dataclasses

    def feed(*plays):
        return dataclasses.replace(pbp, state="LIVE", plays=tuple(plays))

    await env.cog.handle(await resume_from(env.db, goal.sort_order - 1), feed(goal))
    env.send.reset_mock()
    moved = dataclasses.replace(goal, sort_order=goal.sort_order + 20, time_in_period="13:00")
    await env.cog.handle(await get_row(env.db, 1), feed(moved))
    env.send.assert_not_awaited()
    assert "13:00" in env.edit.await_args.kwargs["embed"].footer.text


async def test_period_start_posts_without_gif(env, pbp):
    import dataclasses

    start2 = next(p for p in pbp.plays if p.type == "period-start" and p.period == 2)
    feed = dataclasses.replace(
        pbp, plays=tuple(p for p in pbp.plays if p.sort_order <= start2.sort_order)
    )
    await env.cog.handle(await resume_from(env.db, start2.sort_order - 1, feed), feed)
    embed = env.send.await_args.kwargs["embed"]
    assert embed.title == "🏒 Start of 2nd" and embed.image.url is None
    assert env.send.await_args.kwargs["file"] is None


async def test_uses_guild_siren_and_uploads_it(env, pbp, monkeypatch):
    emoji = type("E", (), {"name": "siren", "animated": True, "__str__": lambda s: "<a:siren:9>"})()
    env.cog.bot.guilds = [SimpleNamespace(emojis=[emoji])]
    await env.cog.handle(await resume_from(env.db, 800, pbp), pbp)
    goal = next(
        c.kwargs["embed"]
        for c in env.send.await_args_list
        if "GOAL" in (c.kwargs["embed"].description or "")
    )
    assert goal.description.startswith("### <a:siren:9> ")

    created = AsyncMock()
    guild = SimpleNamespace(emojis=[], emoji_limit=50, create_custom_emoji=created)
    assert await live_mod.siren_step(env.cog.bot, guild) == "Siren emoji created."
    assert created.await_args_list[-1].kwargs["name"] == "siren"
    assert created.await_args_list[-1].kwargs["image"][:6] == b"GIF89a"
    assert live_mod.Live.setup_steps == ((5, live_mod.siren_step),)


async def test_republished_period_start_and_end_post_once(env, pbp):
    """BUF@TBL 2026020374: the NHL republished "period-start" under a new sortOrder
    and the bot posted "Start of 1st" again. Starts, ends and the game end post once."""
    import dataclasses

    from vezina.nhl.models import Play

    def feed(*plays):
        return dataclasses.replace(pbp, state="LIVE", plays=tuple(plays))

    start = Play(8, "period-start", 1, "00:00", None, {})
    await env.cog.handle(await resume_from(env.db, 0), feed(start))
    assert [c.kwargs["embed"].title for c in env.send.await_args_list] == ["🏒 Start of 1st"]
    assert env.send.await_args.kwargs["wait"] is True

    env.send.reset_mock()
    again = dataclasses.replace(start, sort_order=30)
    await env.cog.handle(await get_row(env.db, 1), feed(start, again))
    env.send.assert_not_awaited()
    assert await last(env.db) == 30

    end = Play(40, "period-end", 1, "20:00", None, {})
    await env.cog.handle(await get_row(env.db, 1), feed(start, end))
    assert env.send.await_count == 1
    env.send.reset_mock()
    end_again = dataclasses.replace(end, sort_order=45)
    await env.cog.handle(await get_row(env.db, 1), feed(start, end, end_again))
    env.send.assert_not_awaited()

    start2 = Play(50, "period-start", 2, "00:00", None, {})
    await env.cog.handle(await get_row(env.db, 1), feed(start, end, start2))
    assert env.send.await_args.kwargs["embed"].title == "🏒 Start of 2nd"


async def test_overturned_goal_is_marked_and_next_goal_posts_fresh(env, pbp):
    """A goal leaves the feed (overturned); a later goal producing the same score
    must get its own post, not an edit of the overturned one."""
    import dataclasses

    goal = next(p for p in pbp.plays if p.sort_order == 804)
    await env.cog.handle(await resume_from(env.db, 800), _unassisted(pbp, 804))
    without = dataclasses.replace(pbp, plays=tuple(p for p in pbp.plays if p.sort_order != 804))

    env.send.reset_mock()
    for _ in range(live_mod.OVERTURN_POLLS - 1):  # a republish gap: not yet
        await env.cog.handle(await get_row(env.db, 1), without)
    assert not any(c.kwargs["embed"].title == "❌ No goal" for c in env.edit.await_args_list)
    await env.cog.handle(await get_row(env.db, 1), without)
    overturned = [c for c in env.edit.await_args_list if c.kwargs["embed"].title == "❌ No goal"]
    assert len(overturned) == 1 and overturned[0].args[2] == 5000

    env.send.reset_mock()
    env.edit.reset_mock()
    later = dataclasses.replace(goal, sort_order=990)
    again = dataclasses.replace(without, plays=(*without.plays, later))
    await env.cog.handle(await get_row(env.db, 1), again)
    texts = [c.kwargs["embed"].description or "" for c in env.send.await_args_list]
    assert any("GOAL" in t for t in texts)  # posted, not swallowed
    assert not any(c.kwargs["embed"].title == "❌ No goal" for c in env.edit.await_args_list)


async def test_goal_republished_past_a_stuck_cursor_is_not_overturned(env, pbp):
    """Posting is stuck on an event after the goal while the NHL republishes the goal
    at a higher sortOrder: it is still in the feed, so it must not read as overturned."""
    import dataclasses

    goal = next(p for p in pbp.plays if p.sort_order == 804)
    upto = dataclasses.replace(pbp, plays=tuple(p for p in pbp.plays if p.sort_order <= 804))
    await env.cog.handle(await resume_from(env.db, 800, upto), upto)
    assert await last(env.db) == 804

    env.send.side_effect = RuntimeError("discord down")  # the game end won't post
    moved = dataclasses.replace(goal, sort_order=990)
    feed = dataclasses.replace(
        pbp,
        plays=(*(p for p in pbp.plays if p.sort_order != 804 and p.sort_order < 990), moved),
    )
    for _ in range(live_mod.OVERTURN_POLLS + 1):
        await env.cog.handle(await get_row(env.db, 1), feed)
    assert await last(env.db) == 835  # still stuck (past the game-ending period end)
    assert not any(c.kwargs["embed"].title == "❌ No goal" for c in env.edit.await_args_list)


async def test_posted_goal_republished_malformed_is_not_overturned_or_reposted(env, pbp):
    """efb.132: a posted goal the NHL republishes malformed (parsed away, its sort
    order in pbp.skipped) is waited for, not marked "No goal", and is not posted a
    second time once it parses again."""
    import dataclasses

    await env.cog.handle(await resume_from(env.db, 800), _unassisted(pbp, 804))
    malformed = dataclasses.replace(
        pbp, plays=tuple(p for p in pbp.plays if p.sort_order != 804), skipped=(804,)
    )
    env.send.reset_mock()
    env.edit.reset_mock()
    for _ in range(live_mod.OVERTURN_POLLS + 2):
        await env.cog.handle(await get_row(env.db, 1), malformed)
    assert not any(c.kwargs["embed"].title == "❌ No goal" for c in env.edit.await_args_list)

    await env.cog.handle(await get_row(env.db, 1), _unassisted(pbp, 804))  # fixed
    texts = [c.kwargs["embed"].description or "" for c in env.send.await_args_list]
    assert not any("GOAL" in t for t in texts)  # no second post, no second siren
    assert not any(c.kwargs["embed"].title == "❌ No goal" for c in env.edit.await_args_list)


async def test_goal_still_missing_after_the_hold_is_overturned(env, pbp, monkeypatch):
    """Once the malformed play is given up on (SKIPPED_HOLD_POLLS), a posted goal
    still missing from the feed is overturned as usual."""
    import dataclasses

    monkeypatch.setattr(live_mod, "SKIPPED_HOLD_POLLS", 2)
    await env.cog.handle(await resume_from(env.db, 800), _unassisted(pbp, 804))
    malformed = dataclasses.replace(
        pbp, plays=tuple(p for p in pbp.plays if p.sort_order != 804), skipped=(804,)
    )
    for _ in range(2 + live_mod.OVERTURN_POLLS):  # held twice, then counted
        await env.cog.handle(await get_row(env.db, 1), malformed)
    overturned = [c for c in env.edit.await_args_list if c.kwargs["embed"].title == "❌ No goal"]
    assert len(overturned) == 1


async def test_topic_spacing_survives_a_restart(db):
    from datetime import timedelta

    text = FakeText()
    cog = await _topic_cog(db)
    set_channels(cog, {88: text})
    cog.clock_texts[5] = "🏒 1st period"
    await cog.tick_topics(now=START)

    restarted = live_mod.Live(cog.bot)  # fresh memory, same DB
    restarted.clock_texts[5] = "🏒 2nd period"
    await restarted.tick_topics(now=START + timedelta(minutes=3))
    assert text.topics == ["EDM at CAR · 🏒 1st period"]  # still within the 5 minutes
    # a moment past 5 min: the first edit's time includes how long it took
    await restarted.tick_topics(now=START + timedelta(minutes=5, seconds=1))
    assert text.topics[-1] == "EDM at CAR · 🏒 2nd period"


async def test_period_command_has_a_per_channel_cooldown(db, pbp, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(live_mod, "monotonic", lambda: clock[0])
    game = ScheduledGame(pbp.game_id, "EDM", "CAR", datetime(2026, 11, 21, tzinfo=UTC), "OFF")
    await store.upsert(db, game)
    await store.update(db, pbp.game_id, text_channel_id=999)
    await store.upsert(db, ScheduledGame(2, "NYR", "BOS", START, "OFF"))
    await store.update(db, 2, text_channel_id=998)
    nhl = SimpleNamespace(play_by_play=AsyncMock(return_value=pbp))
    cog = live_mod.Live(cast(Vezina, SimpleNamespace(db=db, nhl=nhl, config=Config())))
    await invoke(cog.period, cog, _interaction(999))
    clock[0] += 9
    again = _interaction(999)
    await invoke(cog.period, cog, again)
    assert "try again in 1 s" in again.response.send_message.await_args.args[0]
    assert nhl.play_by_play.await_count == 1

    clock[0] += 1  # the cooldown is over; the expired entry is dropped
    await invoke(cog.period, cog, _interaction(998))
    assert nhl.play_by_play.await_count == 2
    assert cog.period_used == {998: 1010.0}


def _numbered_sends(env, fail_at: int | None = None):
    """send_webhook returning message ids 1, 2, ...; the `fail_at`-th call raises."""
    calls = []

    async def send(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == fail_at:
            raise RuntimeError("discord down")
        return SimpleNamespace(id=len(calls))

    env.send.side_effect = send


def _live(pbp, *plays):
    import dataclasses

    return dataclasses.replace(pbp, state="LIVE", plays=tuple(plays))


def _goal_play(pbp, order, scorer, time, away):
    from vezina.nhl.models import Play

    d = {"scoringPlayerId": scorer, "awayScore": away, "homeScore": 0}
    return Play(order, "goal", 1, time, pbp.away.id, d)


async def test_overturn_with_renumbered_later_goal_marks_the_right_posts(env, pbp):
    """Goal A (1-0) is overturned after goal B (2-0) posted and the NHL renumbers
    B to 1-0: A's message becomes "No goal", B's keeps B and shows 1-0."""
    import dataclasses

    x, y = list(pbp.players)[:2]
    _numbered_sends(env)
    a, b = _goal_play(pbp, 10, x, "05:00", 1), _goal_play(pbp, 20, y, "10:00", 2)
    await env.cog.handle(await resume_from(env.db, 0), _live(pbp, a, b))
    assert env.send.await_count == 2  # A is message 1, B message 2

    renumbered = dataclasses.replace(b, sort_order=30, details={**b.details, "awayScore": 1})
    for _ in range(live_mod.OVERTURN_POLLS + 1):
        await env.cog.handle(await get_row(env.db, 1), _live(pbp, renumbered))
    assert env.send.await_count == 2  # nothing reposted
    by_message = {}
    for c in env.edit.await_args_list:
        by_message.setdefault(c.args[2], []).append(c.kwargs["embed"])
    assert [e.title for e in by_message[1]] == ["❌ No goal"]
    assert pbp.players[x] in by_message[1][0].description
    (b_edit,) = by_message[2]
    assert pbp.players[y] in b_edit.description
    assert b_edit.fields[1].value.startswith(f"{pbp.away.abbrev} 1 - 0")

    env.edit.reset_mock()
    c = _goal_play(pbp, 40, x, "15:00", 2)  # a new 2-0 goal gets its own post
    await env.cog.handle(await get_row(env.db, 1), _live(pbp, renumbered, c))
    assert env.send.await_count == 3
    env.edit.assert_not_awaited()


async def test_catch_up_retry_after_a_failed_goal_finishes_the_same_catch_up(env, pbp):
    _numbered_sends(env, fail_at=3)  # summary, goal 1, then goal 2 fails
    await env.cog.handle(await get_row(env.db, 1), pbp)
    assert env.send.await_count == 3

    env.send.reset_mock()
    env.send.side_effect = None
    await env.cog.handle(await get_row(env.db, 1), pbp)
    embeds = [c.kwargs["embed"] for c in env.send.await_args_list]
    assert not any(e.title == "⏩ Catching up" for e in embeds)
    assert len(embeds) == 11  # goals 2..11 and the win; no stale power plays/periods
    assert all("GOAL" in (e.description or "") or "WIN" in (e.description or "") for e in embeds)
    assert await last(env.db) == pbp.plays[-1].sort_order
    assert env.cog.catching_up == {}


def _penalty(pbp, order, time, player, team=None):
    from vezina.nhl.models import Play

    d = {"typeCode": "MIN", "descKey": "hooking", "duration": 2, "committedByPlayerId": player}
    return Play(order, "penalty", 2, time, team or pbp.away.id, d)


async def test_corrected_penalty_time_edits_the_power_play_post(env, pbp):
    player = next(iter(pbp.players))
    _numbered_sends(env)
    pen = _penalty(pbp, 437, "10:36", player)
    await env.cog.handle(await resume_from(env.db, 400), _live(pbp, pen))
    fixed = _penalty(pbp, 440, "10:38", player)
    for _ in range(live_mod.OVERTURN_POLLS + 1):
        await env.cog.handle(await get_row(env.db, 1), _live(pbp, fixed))
    assert env.send.await_count == 1  # not posted twice
    (edit,) = env.edit.await_args_list
    assert edit.args[2] == 1 and edit.kwargs["embed"].footer.text.startswith("10:38")


async def test_rescinded_penalty_marks_the_power_play(env, pbp):
    player = next(iter(pbp.players))
    _numbered_sends(env)
    pen = _penalty(pbp, 437, "10:36", player)
    await env.cog.handle(await resume_from(env.db, 400), _live(pbp, pen))
    for _ in range(live_mod.OVERTURN_POLLS - 1):  # a republish gap: not yet
        await env.cog.handle(await get_row(env.db, 1), _live(pbp))
    env.edit.assert_not_awaited()
    await env.cog.handle(await get_row(env.db, 1), _live(pbp))
    (edit,) = env.edit.await_args_list
    assert edit.kwargs["embed"].description.endswith("rescinded")
    assert edit.kwargs["drop_files"] is True
    back = _penalty(pbp, 450, "10:36", player)  # reinstated: a new post
    await env.cog.handle(await get_row(env.db, 1), _live(pbp, back))
    assert env.send.await_count == 2


async def test_period_command_bad_feed_still_answers(db):
    nhl = SimpleNamespace(play_by_play=AsyncMock(side_effect=KeyError("plays")))
    await store.upsert(
        db, ScheduledGame(42, "EDM", "CAR", datetime(2026, 11, 21, tzinfo=UTC), "LIVE")
    )
    await store.update(db, 42, text_channel_id=999)
    cog = live_mod.Live(cast(Vezina, SimpleNamespace(db=db, nhl=nhl, config=Config())))
    inter = _interaction(999)
    await invoke(cog.period, cog, inter)
    assert "Couldn't read" in inter.followup.send.await_args.args[0]


async def test_renumbered_shootout_is_announced_and_cursor_rewound(env, nhl_fixture):
    """COL@MIN 2026020408 (vezina-2mo): the cursor was left at 9003 by provisional
    shootout sort orders; the final feed ends at 851. The shootout start and the
    win (with the tally) must still be posted, once."""
    from vezina.games import live_posts
    from vezina.games.live_posts import LivePost

    feed = PlayByPlay.from_api(nhl_fixture("pbp_shootout"))
    for n, fp in enumerate(("start:3", "end:3", "start:4", "end:4")):
        await live_posts.save(env.db, 1, fp, LivePost(n + 1, fp, None))
    await env.cog.handle(await resume_from(env.db, 9003, feed), feed)
    embeds = [c.kwargs["embed"] for c in env.send.await_args_list]
    assert embeds[0].title == "🎯 Shootout!"
    assert "COL WIN!" in embeds[1].description
    assert "Final (SO): COL 4 - 3 MIN" in embeds[1].description
    assert [f.name for f in embeds[1].fields] == ["COL shootout · 1/4", "MIN shootout · 0/4"]
    assert len(embeds) == 2
    assert await last(env.db) == feed.plays[-1].sort_order

    env.send.reset_mock()
    await env.cog.handle(await get_row(env.db, 1), feed)
    env.send.assert_not_awaited()


async def test_recovered_game_end_posts_without_new_plays(env, pbp):
    """events.missed found the game end below the cursor, but nothing new came
    after it: it must still be posted."""
    await env.cog.handle(await resume_from(env.db, pbp.plays[-1].sort_order + 3, pbp), pbp)
    (call,) = env.send.await_args_list
    assert "CAR WIN!" in call.kwargs["embed"].description


async def test_topic_edits_stuck_in_a_rate_limit_are_bounded(db, monkeypatch):
    """A 429 sleep inside channel.edit must not hold the other games' topics."""
    import asyncio

    async def stuck(**kwargs):
        await asyncio.sleep(3600)

    monkeypatch.setattr(live_mod, "EDIT_TIMEOUT", 0.01)
    stuck_text, text = FakeText(), FakeText()
    stuck_text.edit.side_effect = stuck
    cog = await _topic_cog(db)
    await store.upsert(db, ScheduledGame(6, "NYR", "BOS", START, "LIVE"))
    await store.update(db, 6, text_channel_id=89)
    set_channels(cog, {88: stuck_text, 89: text})
    cog.clock_texts[5] = cog.clock_texts[6] = "🏒 1st period"
    await asyncio.wait_for(cog.tick_topics(now=START), 1)
    assert text.topics == ["NYR at BOS · 🏒 1st period"]


async def test_one_games_topic_failure_does_not_stop_the_others(db, monkeypatch):
    text = FakeText()
    cog = await _topic_cog(db)
    await store.upsert(db, ScheduledGame(6, "NYR", "BOS", START, "LIVE"))
    await store.update(db, 6, text_channel_id=89)
    set_channels(cog, {88: text, 89: text})
    real_load = store.load_topic

    async def load(db, game_id):
        if game_id == 5:
            raise ValueError("corrupt topic record")
        return await real_load(db, game_id)

    monkeypatch.setattr(store, "load_topic", load)
    cog.clock_texts[5] = cog.clock_texts[6] = "🏒 1st period"
    await cog.tick_topics(now=START)
    assert text.topics == ["NYR at BOS · 🏒 1st period"]


# --- a play the NHL published malformed (skipped by the parser, PlayByPlay.skipped) ---


def _broken(pbp, *plays, skipped):
    import dataclasses

    return dataclasses.replace(_live(pbp, *plays), skipped=skipped)


def _sent(env):
    return [c.kwargs["embed"] for c in env.send.await_args_list]


async def test_goal_published_malformed_posts_once_fixed_and_nothing_twice(env, pbp):
    x, y = list(pbp.players)[:2]
    _numbered_sends(env)
    a = _goal_play(pbp, 10, x, "05:00", 1)
    b = _goal_play(pbp, 20, y, "08:00", 2)  # first published with no periodDescriptor
    c = _goal_play(pbp, 30, x, "12:00", 3)
    broken = _broken(pbp, a, c, skipped=(20,))
    await env.cog.handle(await resume_from(env.db, 0, broken), broken)
    assert env.send.await_count == 2  # a and c don't wait for b
    assert await last(env.db) == 19  # but the cursor does
    await env.cog.handle(await get_row(env.db, 1), broken)  # still malformed
    assert env.send.await_count == 2 and await last(env.db) == 19

    await env.cog.handle(await get_row(env.db, 1), _live(pbp, a, b, c))
    assert env.send.await_count == 3  # b, once; a and c not reposted
    b_post = _sent(env)[-1]
    assert pbp.players[y] in b_post.description
    assert b_post.fields[1].value.startswith(f"{pbp.away.abbrev} 2 - 0")
    assert await last(env.db) == 30
    await env.cog.handle(await get_row(env.db, 1), _live(pbp, a, b, c))
    assert env.send.await_count == 3
    env.edit.assert_not_awaited()  # unchanged repeats are not even edited
    assert env.cog.skipped_polls == {}


async def test_play_that_stays_malformed_stops_holding_the_cursor(env, pbp, monkeypatch, caplog):
    monkeypatch.setattr(live_mod, "SKIPPED_HOLD_POLLS", 2)
    x, y = list(pbp.players)[:2]
    _numbered_sends(env)
    a, c = _goal_play(pbp, 10, x, "05:00", 1), _goal_play(pbp, 30, y, "12:00", 3)
    broken = _broken(pbp, a, c, skipped=(20,))
    await env.cog.handle(await resume_from(env.db, 0, broken), broken)
    await env.cog.handle(await get_row(env.db, 1), broken)
    assert env.send.await_count == 2 and await last(env.db) == 19
    await env.cog.handle(await get_row(env.db, 1), broken)  # third poll: given up on
    assert await last(env.db) == 30
    assert "still malformed" in caplog.text

    d = _goal_play(pbp, 40, x, "15:00", 4)
    await env.cog.handle(await get_row(env.db, 1), _broken(pbp, a, c, d, skipped=(20,)))
    assert env.send.await_count == 3 and await last(env.db) == 40
    assert pbp.players[x] in _sent(env)[-1].description
    env.cog.forget(1)
    assert env.cog.skipped_polls == {}


async def test_catch_up_held_below_a_malformed_goal_summarises_once(env, pbp):
    import dataclasses

    goal = [p for p in pbp.plays if p.type == "goal"][4]
    rest = tuple(p for p in pbp.plays if p is not goal)
    broken = dataclasses.replace(pbp, plays=rest, skipped=(goal.sort_order,))
    _numbered_sends(env)
    await env.cog.handle(await get_row(env.db, 1), broken)  # restart: catch-up
    assert _sent(env)[0].title == "⏩ Catching up"
    assert len(_sent(env)) == 1 + 10 + 1  # summary, the 10 parsed goals, the win
    assert await last(env.db) == goal.sort_order - 1

    await env.cog.handle(await get_row(env.db, 1), broken)
    assert env.send.await_count == 12  # no second summary, no skipped events flood

    await env.cog.handle(await get_row(env.db, 1), pbp)  # the goal parses now
    assert env.send.await_count == 13
    assert "GOAL" in (_sent(env)[-1].description or "")
    assert await last(env.db) == pbp.plays[-1].sort_order
    assert env.cog.catching_up == {}


# ---- end-of-period and end-of-game cards -------------------------------------------


def _card_cog(db, nhl_fixture, charts):
    """A cog whose NHL client returns the final game's feed, and `charts` as
    successive shift charts (an Exception in it is raised)."""
    nhl = SimpleNamespace(
        play_by_play=AsyncMock(return_value=PlayByPlay.from_api(nhl_fixture("pbp_final"))),
        boxscore=AsyncMock(return_value=nhl_fixture("boxscore_final")),
        shift_charts=AsyncMock(side_effect=charts),
    )
    bot = SimpleNamespace(db=db, nhl=nhl, config=Config(), get_cog=lambda name: None, guilds=[])
    return live_mod.Live(cast(Vezina, bot))


async def test_period_card_waits_for_the_shift_charts_then_stops(db, nhl_fixture, monkeypatch):
    from vezina.games.events import PeriodEnd, Score

    await _final_game(db)
    edit, slept = AsyncMock(), AsyncMock()
    monkeypatch.setattr(live_mod, "edit_webhook_message", edit)
    monkeypatch.setattr(live_mod, "sleep", slept)
    charts = nhl_fixture("shiftcharts_final")
    lagging = {**charts, "data": [r for r in charts["data"] if r.get("period") == 1]}
    cog = _card_cog(db, nhl_fixture, [RuntimeError("down"), lagging, lagging, charts])
    event = PeriodEnd(0, 2, "REG", Score("EDM", "CAR", 4, 5))
    await cog.period_card(7, event, 321)
    # down, then lagging twice: never an incomplete card; complete: edited in, once
    assert edit.await_count == 1 and slept.await_count == 3
    (call,) = edit.await_args_list
    assert call.args[2] == 321
    embed = call.kwargs["embed"]
    assert embed.title == "End of 2nd" and embed.description is None  # the image has the score
    assert embed.image.url == "attachment://period.png"
    file = call.kwargs["file"]
    assert file.filename == "period.png" and "time on ice" in file.description


async def test_period_card_gives_up_after_its_window_or_a_deleted_post(
    db, nhl_fixture, monkeypatch
):
    from vezina.games.events import PeriodEnd, Score

    await _final_game(db)
    clock = iter([0.0, 100.0, 10_000.0])
    monkeypatch.setattr(live_mod, "monotonic", lambda: next(clock))
    slept = AsyncMock()
    monkeypatch.setattr(live_mod, "sleep", slept)
    edit = AsyncMock()
    monkeypatch.setattr(live_mod, "edit_webhook_message", edit)
    event = PeriodEnd(0, 2, "REG", Score("EDM", "CAR", 4, 5))
    cog = _card_cog(db, nhl_fixture, [{"data": []}] * 5)
    await cog.period_card(7, event, 321)
    edit.assert_not_awaited()  # never complete: the post keeps its text
    assert slept.await_count == 1

    edit.side_effect = not_found()
    monkeypatch.setattr(live_mod, "monotonic", lambda: 0.0)
    cog = _card_cog(db, nhl_fixture, [nhl_fixture("shiftcharts_final")] * 5)
    await cog.period_card(7, event, 321)
    assert edit.await_count == 1  # the post is gone: no retry


def _final_card_cog(db, nhl_fixture, odds_db=None):
    cog = _summary_cog(db, nhl_fixture)
    nhl = cog.bot.nhl
    nhl.play_by_play = AsyncMock(return_value=PlayByPlay.from_api(nhl_fixture("pbp_final")))
    cog.bot.odds_db = odds_db
    return cog


async def test_post_summary_waits_until_every_part_is_published(db, nhl_fixture, monkeypatch):
    """A star's photo not out yet: no card (never an incomplete one) until it is."""
    await _final_game(db)
    sent = AsyncMock()
    monkeypatch.setattr(live_mod, "send_webhook", sent)
    cog = _final_card_cog(db, nhl_fixture)
    headshot = cast(AsyncMock, cog.bot.nhl.headshot)
    headshot.return_value = None
    assert await cog.post_summary(7, now=SOON) is False
    sent.assert_not_awaited()
    assert await store.summary_pending(db) == [7]
    headshot.return_value = _photo()
    assert await cog.post_summary(7, now=SOON) is True
    kwargs = sent.await_args_list[-1].kwargs
    assert kwargs["file"].description.startswith("CAR WIN · Final: EDM 4 - 7 CAR")
    urls = [c.args[0] for c in headshot.await_args_list]
    assert all(u.startswith("https://assets.nhle.com/") for u in urls)


async def test_post_summary_posts_late_data_however_late(db, nhl_fixture, monkeypatch):
    """The photos arriving two hours after the final: the card, then."""
    await _final_game(db)
    sent = AsyncMock()
    monkeypatch.setattr(live_mod, "send_webhook", sent)
    cog = _final_card_cog(db, nhl_fixture)
    headshot = cast(AsyncMock, cog.bot.nhl.headshot)
    headshot.return_value = None
    assert await cog.post_summary(7, now=LATE) is False
    headshot.return_value = _photo()
    assert await cog.post_summary(7, now=datetime(2026, 11, 21, 23, 0, tzinfo=UTC)) is True
    assert sent.await_args_list[-1].kwargs["file"].filename == "final.png"


async def test_post_summary_retries_when_drawing_fails(db, nhl_fixture, monkeypatch):
    from vezina.games import final_card

    await _final_game(db)
    sent = AsyncMock()
    monkeypatch.setattr(live_mod, "send_webhook", sent)
    real = final_card.render
    monkeypatch.setattr(final_card, "render", MagicMock(side_effect=OSError("font")))
    cog = _final_card_cog(db, nhl_fixture)
    assert await cog.post_summary(7, now=SOON) is False
    sent.assert_not_awaited()  # no text instead
    monkeypatch.setattr(final_card, "render", real)
    assert await cog.post_summary(7, now=SOON) is True
    assert sent.await_args_list[-1].kwargs["file"].filename == "final.png"


async def test_underdog_line_from_the_closing_odds(db, nhl_fixture, tmp_path):
    from vezina.odds import cache as odds_cache
    from vezina.odds.cache import Event, Price, Usage

    pbp = PlayByPlay.from_api(nhl_fixture("pbp_final"))
    assert (await _final_card_cog(db, nhl_fixture).underdog(pbp)) == ""  # [parlays] off
    odds = await odds_cache.open_cache(str(tmp_path / "odds.sqlite3"))
    try:
        start = datetime(2026, 11, 21, 0, tzinfo=UTC)
        await odds_cache.save_fetch(
            odds,
            "theoddsapi",
            at=datetime(2026, 11, 20, 23, tzinfo=UTC),
            endpoint="/odds",
            markets=("moneyline",),
            usage=Usage(),
            events=[Event("theoddsapi", "e1", "EDM", "CAR", start, pbp.game_id)],
            prices=[
                Price("e1", "moneyline", "CAR", None, 2650, "dk"),
                Price("e1", "moneyline", "EDM", None, 1500, "dk"),
            ],
        )
        cog = _final_card_cog(db, nhl_fixture, odds)
        assert await cog.underdog(pbp) == "UNDERDOG WIN · CAR +165"
    finally:
        await odds.close()
