import asyncio
import itertools
import sqlite3
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import (
    fake_category,
    fake_channel,
    fake_guild,
    fake_interaction,
    fake_member,
    fake_role,
    forbidden,
    invoke,
)
from tests.swearjar.seed import AT, seed
from vezina import names
from vezina.cogs import moderation as mod
from vezina.cogs import swearjar as cog_mod
from vezina.cogs.cutover import Cutover
from vezina.config import Config
from vezina.moderation.wordlists import Wordlists
from vezina.nhl.teams import team as team_of
from vezina.services.choices import CHOICE_NAME_MAX
from vezina.swearjar import store

CFG = Config()
WORDS = Wordlists(
    severe=frozenset(),
    report=frozenset(),
    phishing_domains=frozenset(),
    profanity=frozenset(
        {"shit", "damn", "fuck", "fucking", "fucker", "fucks"}
        | {"pr1ck", "prick", "prickhead", "pricks"}  # "prick" is counted as pr1ck
    ),
)


@pytest.fixture
def env(db):
    feed = fake_channel(names.SWEAR_JAR, fake_category(names.COMMUNITY), channel_id=50)
    guild = fake_guild(roles=[fake_role(CFG.roles.swear_jar, 3)], channels=[feed])
    bot: Any = SimpleNamespace(
        db=db, config=CFG, add_dynamic_items=MagicMock(), guilds=[guild], get_guild=lambda _: guild
    )
    moderation = mod.Moderation(bot, WORDS)
    bot.get_cog = lambda name: moderation if name == mod.COG_NAME else None
    return SimpleNamespace(
        cog=cog_mod.SwearJar(bot), bot=bot, guild=guild, feed=feed, moderation=moderation
    )


def channel_seen_by(name, cid, *, everyone=True, minors=True, nsfw=False) -> Any:
    """A Hockey channel @everyone and the minor role may view (or not)."""
    ch = fake_channel(name, fake_category(names.HOCKEY), channel_id=cid)
    ch.nsfw = nsfw
    ch.permissions_for = MagicMock(
        side_effect=lambda role: discord.Permissions(
            view_channel=minors if role.name == CFG.roles.minor else everyone
        )
    )
    return ch


def thread_in(parent, cid, kind=discord.ChannelType.public_thread) -> Any:
    thread = MagicMock(spec=discord.Thread)
    thread.id, thread.name, thread.parent, thread.type = cid, "trade talk", parent, kind
    return thread


_message_ids = itertools.count(1)


def message(
    env, content, *, author=7, channel=None, bot=False, webhook_id=None, guild=True, mid=None
):
    general = channel_seen_by("hockey-general", 8)
    return SimpleNamespace(
        id=next(_message_ids) if mid is None else mid,
        guild=env.guild if guild else None,
        webhook_id=webhook_id,
        author=SimpleNamespace(id=author, name=f"user{author}", bot=bot),
        channel=channel or general,
        content=content,
        created_at=AT,
    )


def posted(env) -> list[str]:
    return [call.args[0] for call in env.feed.send.await_args_list]


async def test_swearing_is_counted_and_announced_without_the_word(env):
    await env.cog.on_clean_message(message(env, "shit, fucking hell, shit"))
    await env.cog.on_clean_message(message(env, "damn"))
    assert await store.total(env.bot.db, 7) == 4
    await env.cog.post_pending()
    (text,) = posted(env)
    stamp = f"<t:{int(AT.timestamp())}:t>"
    assert text.splitlines() == [
        f"<@7> swore in <#8> · {stamp} · total **3** · +3",
        f"<@7> swore in <#8> · {stamp} · total **4**",
    ]
    for word in ("shit", "fuck", "damn"):
        assert word not in text
    mentions = env.feed.send.await_args.kwargs["allowed_mentions"]
    assert mentions.to_dict() == discord.AllowedMentions.none().to_dict()
    assert env.cog.pending == []


async def test_clean_message_without_swearing_adds_nothing(env):
    await env.cog.on_clean_message(message(env, "what a goal"))
    assert env.cog.pending == []
    assert await store.total(env.bot.db, 7) == 0


async def test_flagged_messages_stay_up_and_count(env):
    await env.cog.on_clean_message(message(env, "shit"), flagged=True)
    assert await store.total(env.bot.db, 7) == 1


async def test_members_who_never_joined_are_counted_and_announced(env):
    """The role only decides who sees #swear-jar: the author doesn't hold it."""
    await env.cog.on_clean_message(message(env, "damn", author=12))
    assert await store.total(env.bot.db, 12) == 1
    assert env.cog.pending[0].startswith("<@12> swore in")


def staff_thread():
    parent = fake_channel(names.MODERATORS, fake_category(names.STAFF), channel_id=9)
    return SimpleNamespace(id=90, name="case", parent=parent)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"guild": False},
        {"bot": True},
        {"webhook_id": 123},  # the link fixer's repost of a counted message
        {"channel": fake_channel(names.MODERATORS, fake_category(names.STAFF), channel_id=9)},
        {"channel": fake_channel("old", fake_category(names.ARCHIVE), channel_id=9)},
        {"channel": fake_channel(names.EXILE, fake_category(names.EXILE_CATEGORY), channel_id=9)},
        {"channel": fake_channel(names.SWEAR_JAR, fake_category(names.COMMUNITY), channel_id=50)},
        {"channel": staff_thread()},
    ],
)
async def test_skipped_sources_are_not_counted(env, kwargs):
    await env.cog.on_clean_message(message(env, "shit shit", **kwargs))
    assert await store.total(env.bot.db, 7) == 0
    assert env.cog.pending == []


async def test_a_thread_counts_like_its_channel_and_links_the_thread(env):
    thread = thread_in(channel_seen_by("hockey-general", 8), 80)
    await env.cog.on_clean_message(message(env, "damn", channel=thread))
    assert "swore in <#80>" in env.cog.pending[0]


@pytest.mark.parametrize(
    ("channel", "shown"),
    [
        (channel_seen_by(names.NEWS, 30, everyone=False), names.NEWS),
        (channel_seen_by("freaky-memes", 31, minors=False), "freaky-memes"),
        (channel_seen_by("nsfw", 32, nsfw=True), "nsfw"),
        (thread_in(channel_seen_by("hidden", 33, everyone=False), 330), "hidden"),
        (
            thread_in(channel_seen_by("hockey-general", 8), 80, discord.ChannelType.private_thread),
            "hockey-general",
        ),
    ],
)
async def test_a_channel_not_everyone_sees_is_named_unlinked(env, channel, shown):
    """#swear-jar is for everyone, minors too: the rule #boarding reposts by
    decides the link; a link to a hidden channel would read 'No Access'."""
    env.guild.roles.append(fake_role(CFG.roles.minor, 4))
    await env.cog.on_clean_message(message(env, "shit damn", channel=channel))
    assert await store.total(env.bot.db, 7) == 2
    (line,) = env.cog.pending
    assert line.startswith(f"<@7> swore in #{shown} · ")
    assert "<#" not in line and "trade talk" not in line


@pytest.mark.parametrize("in_thread", [False, True])
async def test_a_hidden_team_channel_is_named_in_plain_text(env, in_thread):
    team = fake_channel(
        "penguins-general", fake_category(names.team_category(team_of("PIT"))), channel_id=34
    )
    team.nsfw = False
    team.permissions_for = MagicMock(return_value=discord.Permissions(view_channel=False))
    channel = thread_in(team, 340, discord.ChannelType.private_thread) if in_thread else team
    env.guild.roles.append(fake_role(CFG.roles.minor, 4))
    await env.cog.on_clean_message(message(env, "shit", channel=channel))
    (line,) = env.cog.pending
    assert line.startswith("<@7> swore in #penguins-general · ")
    assert "<#" not in line and "trade talk" not in line


async def test_a_channel_every_member_and_minor_sees_is_named(env):
    env.guild.roles.append(fake_role(CFG.roles.minor, 4))
    await env.cog.on_clean_message(message(env, "shit"))
    assert "swore in <#8>" in env.cog.pending[0]


async def test_counts_follow_wordlist_changes(env):
    """/wordlist remove rebuilds Moderation's matcher; the swear jar uses it."""
    env.moderation.reload_wordlists(
        Wordlists(
            severe=frozenset(),
            report=frozenset(),
            phishing_domains=frozenset(),
            profanity=WORDS.profanity,
            custom_remove=frozenset({"damn"}),
        )
    )
    await env.cog.on_clean_message(message(env, "damn shit damn"))
    assert await store.total(env.bot.db, 7) == 1


async def test_without_the_moderation_cog_nothing_is_counted(env):
    env.bot.get_cog = lambda name: None
    await env.cog.on_clean_message(message(env, "shit"))
    assert await store.total(env.bot.db, 7) == 0


async def test_a_burst_becomes_few_messages(env):
    for i in range(60):
        await env.cog.on_clean_message(message(env, "shit", author=100 + i))
    await env.cog.post_pending()
    assert 1 < len(posted(env)) <= 3
    assert sum(len(text.splitlines()) for text in posted(env)) == 60


async def test_pending_lines_are_bounded(env):
    for i in range(cog_mod.PENDING_MAX + 20):
        env.cog.queue(f"line {i}")
    assert len(env.cog.pending) == cog_mod.PENDING_MAX
    assert env.cog.pending[-1] == f"line {cog_mod.PENDING_MAX + 19}"


async def test_a_missing_channel_drops_lines_without_errors(env):
    env.guild.channels.clear()
    env.guild.text_channels.clear()
    await env.cog.on_clean_message(message(env, "shit"))
    await env.cog.post_pending()
    assert env.cog.pending == []
    assert await store.total(env.bot.db, 7) == 1  # still counted


async def test_an_archived_swear_jar_doesnt_count_as_the_channel(env):
    env.feed.category = fake_category(names.ARCHIVE)
    env.cog.queue("line")
    await env.cog.post_pending()
    env.feed.send.assert_not_awaited()
    assert env.cog.pending == []


async def test_a_failed_post_is_retried(env):
    env.feed.send.side_effect = [discord.HTTPException(MagicMock(status=500), "down"), None]
    env.cog.queue("line")
    await env.cog.post_pending()
    assert env.cog.pending == ["line"]
    await env.cog.post_pending()
    assert env.cog.pending == []


async def test_unload_posts_the_last_batch(env):
    env.cog.flush = MagicMock()
    env.cog.queue("line")
    await env.cog.cog_unload()
    assert posted(env) == ["line"]


# --- Deleted messages ---------------------------------------------------------------


def deleted(message_id) -> Any:
    return SimpleNamespace(message_id=message_id)


def bulk_deleted(*message_ids) -> Any:
    return SimpleNamespace(message_ids=set(message_ids))


async def test_a_deleted_message_has_its_counts_taken_back(env):
    await env.cog.on_clean_message(message(env, "shit damn", mid=500))
    await env.cog.on_clean_message(message(env, "shit", mid=501))
    env.cog.pending.clear()
    await env.cog.on_raw_message_delete(deleted(500))
    assert await store.total(env.bot.db, 7) == 1
    assert env.cog.pending == []  # no #swear-jar line for it


async def test_a_bulk_delete_takes_every_counted_message_back(env):
    await env.cog.on_clean_message(message(env, "shit", mid=500))
    await env.cog.on_clean_message(message(env, "fuck fuck", author=8, mid=501))
    await env.cog.on_clean_message(message(env, "damn", mid=502))
    await env.cog.on_raw_bulk_message_delete(bulk_deleted(500, 501, 999))
    assert await store.total(env.bot.db, 7) == 1
    assert await store.total(env.bot.db, 8) == 0


async def test_deleting_an_uncounted_message_changes_nothing(env):
    await env.cog.on_clean_message(message(env, "shit", mid=500))
    await env.cog.on_clean_message(message(env, "what a goal", mid=501))
    await env.cog.on_raw_message_delete(deleted(501))
    await env.cog.on_raw_message_delete(deleted(999))
    assert await store.total(env.bot.db, 7) == 1


async def test_a_second_delete_event_is_harmless(env):
    await env.cog.on_clean_message(message(env, "shit", mid=500))
    await env.cog.on_clean_message(message(env, "damn", mid=501))
    await env.cog.on_raw_message_delete(deleted(500))
    await env.cog.on_raw_message_delete(deleted(500))
    await env.cog.on_raw_bulk_message_delete(bulk_deleted(500))
    assert await store.total(env.bot.db, 7) == 1


async def test_a_message_deleted_before_its_count_lands_is_taken_back(env):
    """Its delete event can come while moderation is still checking it."""
    await env.cog.on_raw_message_delete(deleted(600))
    await env.cog.on_raw_bulk_message_delete(bulk_deleted(601))
    await env.cog.on_clean_message(message(env, "shit", mid=600))
    await env.cog.on_clean_message(message(env, "damn", mid=601))
    await env.cog.on_clean_message(message(env, "fuck", mid=602))
    assert await store.total(env.bot.db, 7) == 1
    assert len(env.cog.pending) == 1  # no #swear-jar line for the deleted ones


async def test_deleted_ids_are_bounded(env, monkeypatch):
    monkeypatch.setattr(cog_mod, "DELETED_REMEMBERED", 3)
    env.cog.remember_deleted([1, 2, 3])
    env.cog.remember_deleted([1, 4])  # 1 seen again: kept as the latest
    assert list(env.cog.deleted_ids) == [3, 1, 4]


async def test_a_deleted_thread_has_its_counts_taken_back(env):
    thread = thread_in(channel_seen_by("hockey-general", 8), 80)
    await env.cog.on_clean_message(message(env, "shit damn", channel=thread))
    await env.cog.on_clean_message(message(env, "fuck", author=8, channel=thread))
    await env.cog.on_clean_message(message(env, "shit"))
    await env.cog.on_raw_thread_delete(SimpleNamespace(thread_id=80))
    assert await store.total(env.bot.db, 7) == 1
    assert await store.total(env.bot.db, 8) == 0


async def test_a_message_counted_twice_adds_once_and_posts_once(env):
    await env.cog.on_clean_message(message(env, "shit", mid=500))
    await env.cog.on_clean_message(message(env, "shit", mid=500))
    assert await store.total(env.bot.db, 7) == 1
    assert len(env.cog.pending) == 1


# --- /cutover swears -----------------------------------------------------------


def history_of(*messages) -> MagicMock:
    """A channel's `history(limit=None)`: `messages`, newest first."""

    async def walk():
        for m in messages:
            yield m

    return MagicMock(side_effect=lambda **kw: walk())


def readable(ch, history: bool = True) -> Any:
    """`ch` the bot may view, and read the history of unless `history` is False."""
    ch.permissions_for = MagicMock(
        return_value=discord.Permissions(view_channel=True, read_message_history=history)
    )
    return ch


def old_message(env, channel, content, *, author=7, **kwargs) -> Any:
    """A message from history: its author a member unless `author` isn't one."""
    m = message(env, content, author=author, channel=channel, **kwargs)
    m.type, m.interaction_metadata = discord.MessageType.default, None
    return m


@pytest.fixture
def server(env):
    """env's guild with history: #hockey-general (and an active thread),
    #trade-talk (an archived thread), a forum's archived post, a voice
    channel's chat, an unreadable channel and a staff channel."""
    guild = env.guild
    guild.me = fake_member(999, guild=guild)
    guild.members = [fake_member(uid, guild=guild) for uid in (7, 8, 9)]
    general = readable(channel_seen_by("hockey-general", 8))
    trade = readable(channel_seen_by("trade-talk", 10))
    voice = fake_channel("Hockey Voice", fake_category(names.HOCKEY), discord.VoiceChannel)
    voice.id = 11
    secret = fake_channel("secret", fake_category(names.HOCKEY), channel_id=12)
    hidden = readable(secret, history=False)
    staff = fake_channel(names.MODERATORS, fake_category(names.STAFF), channel_id=13)
    forum = fake_channel("memes", fake_category(names.HOCKEY), discord.ForumChannel)
    forum.id = 14
    thread = thread_in(general, 80)
    thread.mention = "<#80>"
    archived = thread_in(trade, 81)
    post = thread_in(forum, 82)
    general.history = history_of(
        old_message(env, general, "shit shit"),
        old_message(env, general, "what a goal"),
        old_message(env, general, "fuck", bot=True),
        old_message(env, general, "fuck", webhook_id=5),
        old_message(env, general, "damn", author=55),  # left the server
        old_message(env, general, "shit", author=8, mid=4242),
    )
    thread.history = history_of(old_message(env, thread, "damn", author=8))
    trade.history = history_of(old_message(env, trade, "what a trade"))
    archived.history = history_of(old_message(env, archived, "shit", author=9))
    post.history = history_of(old_message(env, post, "fuck"))
    voice.history = history_of(old_message(env, voice, "damn it, shit", author=9))
    staff.history = history_of(old_message(env, staff, "shit"))
    hidden.history = history_of(old_message(env, hidden, "shit"))
    trade.archived_threads = MagicMock(side_effect=lambda **kw: history_of(archived)())
    general.archived_threads = MagicMock(side_effect=lambda **kw: history_of()())
    forum.archived_threads = MagicMock(side_effect=lambda **kw: history_of(post)())
    guild.text_channels = [env.feed, general, trade, hidden, staff]
    guild.voice_channels = [voice]
    guild.threads = [thread]
    guild.forums = [forum]
    env.feed.history = history_of()
    return SimpleNamespace(
        general=general, hidden=hidden, staff=staff, thread=thread, archived=archived, post=post
    )


def moderator(env) -> Any:
    return fake_interaction(client=env.bot, user=fake_member(1), guild=env.guild)


async def run_backfill(env, inter=None) -> Any:
    inter = inter or moderator(env)
    await env.cog.start_backfill(inter)
    assert env.cog.backfill_task is not None
    await env.cog.backfill_task
    return inter


async def test_backfill_counts_earlier_messages_quietly(env, server, monkeypatch):
    monkeypatch.setattr(cog_mod, "record", journal := MagicMock())
    # counted live already: not counted again
    await env.cog.on_clean_message(old_message(env, server.general, "shit", author=8, mid=4242))
    env.cog.pending.clear()
    inter = await run_backfill(env)
    # 7: shit x2 (#hockey-general), fuck (forum post); 8: shit (once), damn (thread)
    # 9: shit (archived thread), damn + shit (voice chat)
    assert await store.total(env.bot.db, 7) == 3
    assert await store.total(env.bot.db, 8) == 2
    assert await store.total(env.bot.db, 9) == 3
    assert await store.total(env.bot.db, 55) == 0  # not a member any more
    env.feed.send.assert_not_awaited()  # nothing for #swear-jar
    assert env.cog.pending == []
    server.staff.history.assert_not_called()  # an uncounted channel isn't read
    env.feed.history.assert_not_called()
    server.hidden.history.assert_not_called()
    (start, start_kwargs), (report, report_kwargs) = inter.sent
    assert "background" in start and start_kwargs["ephemeral"] is True
    assert report_kwargs["ephemeral"] is True
    assert report.splitlines() == [
        "Swear jar count done: 11 messages read in 6 channels and threads, "
        "5 swearing messages newly counted.",
        "Skipped (no access): 1",
        "<#12>",
    ]
    (call,) = journal.call_args_list
    assert call.args[1] == "swear_backfill"
    assert call.args[2].startswith("🤬 <@1> ran /cutover swears: 11 messages read, 5 swearing")
    assert call.kwargs == {"by": 1, "scanned": 11, "counted": 5, "channels": 6, "skipped": 1}


async def test_a_backfill_rerun_counts_nothing_twice(env, server):
    await run_backfill(env)
    totals = [await store.total(env.bot.db, uid) for uid in (7, 8, 9)]
    inter = await run_backfill(env)  # the same history again
    assert [await store.total(env.bot.db, uid) for uid in (7, 8, 9)] == totals
    assert "0 swearing messages newly counted" in inter.sent[-1][0]


async def test_backfill_skips_a_channel_that_refuses_its_history(env, server):
    def refuse(**kw):
        raise forbidden("Missing Access")

    server.thread.history = MagicMock(side_effect=refuse)
    inter = await run_backfill(env)
    assert inter.sent[-1][0].splitlines()[1:] == ["Skipped (no access): 2", "<#12>", "<#80>"]
    assert await store.total(env.bot.db, 7) == 3  # the rest was counted


async def test_backfill_runs_one_at_a_time(env, server):
    gate = asyncio.Event()

    async def slow(**kw):
        await gate.wait()
        return cog_mod.BackfillTally()

    env.cog.backfill = MagicMock(side_effect=lambda guild, matcher: slow())
    first = moderator(env)
    await env.cog.start_backfill(first)
    second = moderator(env)
    await env.cog.start_backfill(second)
    ((text, kwargs),) = second.sent
    assert text == cog_mod.BACKFILL_RUNNING and kwargs["ephemeral"] is True
    gate.set()
    assert env.cog.backfill_task is not None
    await env.cog.backfill_task
    assert "done" in first.sent[-1][0]


def answered_slowly(inter) -> Any:
    """`inter` whose response takes a request (yields) before it is sent."""
    send = inter.response.send_message

    async def slow_send(*args, **kwargs):
        await asyncio.sleep(0)
        await send(*args, **kwargs)

    inter.response.send_message = AsyncMock(side_effect=slow_send)
    return inter


async def test_two_quick_backfill_starts_run_once(env, server):
    gate = asyncio.Event()

    async def slow(**kw):
        await gate.wait()
        return cog_mod.BackfillTally()

    env.cog.backfill = MagicMock(side_effect=lambda guild, matcher: slow())
    first, second = answered_slowly(moderator(env)), answered_slowly(moderator(env))
    await asyncio.gather(env.cog.start_backfill(first), env.cog.start_backfill(second))
    assert second.sent == [(cog_mod.BACKFILL_RUNNING, {"ephemeral": True})]
    env.cog.backfill.assert_called_once()
    gate.set()
    assert env.cog.backfill_task is not None
    await env.cog.backfill_task


async def test_a_message_deleted_while_the_backfill_holds_it_isnt_counted(env, server):
    """History is read newest first and recorded in batches: a message can be
    deleted after it is read, before its batch is recorded."""
    read = history_of(
        old_message(env, server.general, "shit shit", mid=4300),
        old_message(env, server.general, "damn", mid=4301),
    )

    async def walk_deleting(**kw):
        async for m in read():
            yield m
            if m.id == 4300:  # its author deletes it as the scan goes on
                await env.cog.on_raw_message_delete(deleted(4300))

    server.general.history = MagicMock(side_effect=walk_deleting)
    inter = await run_backfill(env)
    # 7: damn (#hockey-general), fuck (forum post); not shit x2
    assert await store.total(env.bot.db, 7) == 2
    assert "5 swearing messages newly counted" in inter.sent[-1][0]  # 6 with it


async def test_unload_cancels_a_running_backfill(env, server):
    env.cog.backfill = MagicMock(side_effect=lambda guild, matcher: asyncio.Event().wait())
    env.cog.flush = MagicMock()
    await env.cog.start_backfill(moderator(env))
    task = env.cog.backfill_task
    assert task is not None
    await env.cog.cog_unload()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_failed_backfill_is_reported(env, server):
    env.cog.backfill = AsyncMock(side_effect=sqlite3.OperationalError("locked"))
    inter = await run_backfill(env)
    assert "failed part way (OperationalError)" in inter.sent[-1][0]


async def test_backfill_needs_the_moderation_cog(env, server):
    env.bot.get_cog = lambda name: None
    inter = moderator(env)
    await env.cog.start_backfill(inter)
    assert env.cog.backfill_task is None
    ((text, _),) = inter.sent
    assert "moderation" in text


async def test_cutover_swears_starts_the_swear_jar_backfill(env, server):
    cutover = Cutover(env.bot)
    # not a SwearJar: the loaded cog's class isn't the one cutover could import
    jar = SimpleNamespace(start_backfill=AsyncMock())
    moderation = env.bot.get_cog(mod.COG_NAME)
    cogs = {mod.COG_NAME: moderation, cog_mod.COG_NAME: jar}
    env.bot.get_cog = cogs.get
    inter = moderator(env)
    await invoke(cutover.swears, cutover, inter)
    jar.start_backfill.assert_awaited_once_with(inter)
    del cogs[cog_mod.COG_NAME]
    inter = moderator(env)
    await invoke(cutover.swears, cutover, inter)
    ((text, _),) = inter.sent
    assert text == "The swear jar isn't loaded."


# --- /swearers ----------------------------------------------------------------------


def test_swearers_is_top_level_without_a_cooldown():
    assert [c.name for c in cog_mod.SwearJar.__cog_app_commands__] == ["swearers"]
    assert cog_mod.SwearJar.swearers.checks == []
    assert [p.name for p in cog_mod.SwearJar.swearers.parameters] == ["word"]
    assert not cog_mod.SwearJar.swearers.parameters[0].required


def leaders_interaction(env) -> Any:
    inter = fake_interaction(client=env.bot, user=fake_member(1), guild=env.guild)
    inter.delete_original_response = AsyncMock()
    return inter


async def board(env, word=None) -> tuple[Any, Any]:
    inter = leaders_interaction(env)
    await invoke(env.cog.swearers, env.cog, inter, word)
    ((content, kwargs),) = inter.sent
    assert content is None
    assert inter.response.deferred == [{"thinking": True}]  # public, not ephemeral
    assert not kwargs.get("ephemeral")
    assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    return kwargs["embed"], inter


async def test_leaders_overall_answer_publicly_without_pings(env):
    await seed(env.bot.db, 1, {"shit": 2}, AT)
    await seed(env.bot.db, 2, {"fuck": 3, "damn": 2}, AT)
    embed, _ = await board(env)
    assert embed.title == "Swear jar"
    assert embed.description == "1. <@2> · **5**\n2. <@1> · **2**"


async def test_leaders_for_a_word_cover_its_listed_forms(env):
    await seed(env.bot.db, 1, {"fucking": 4}, AT)
    await seed(env.bot.db, 2, {"fuck": 1, "shit": 9}, AT)
    embed, _ = await board(env, "FUCK")
    assert embed.title == "Swear jar: fuck"
    assert embed.description == "1. <@1> · **4**\n2. <@2> · **1**"
    assert embed.footer.text == "Counts fuck, fucker, fucking, fucks"


async def test_leaders_for_a_disguised_word_find_its_term(env):
    await seed(env.bot.db, 1, {"shit": 2}, AT)
    embed, _ = await board(env, "$h!iiit")
    assert embed.title == "Swear jar: shit"
    assert embed.footer is None or embed.footer.text is None


@pytest.mark.parametrize("word", ["prick", "pr1ck", "PRICKS"])
async def test_leaders_for_a_spelling_variant_find_its_counts(env, word):
    """ "prick" is counted under pr1ck (same normalized word, sorted first)."""
    await env.cog.on_clean_message(message(env, "prick", author=1))
    await env.cog.on_clean_message(message(env, "pricks pricks", author=2))
    await env.cog.on_clean_message(message(env, "prickhead", author=3))
    embed, _ = await board(env, word)
    assert embed.title == "Swear jar: pr1ck"
    assert embed.description == "1. <@2> · **2**\n2. <@1> · **1**\n3. <@3> · **1**"
    assert embed.footer.text == "Counts pr1ck, prick, prickhead, pricks"


async def test_leaders_for_a_listed_plural_find_its_singular_counts(env):
    """ "fucks" is listed, but counted under fuck (the plural suffix)."""
    await env.cog.on_clean_message(message(env, "fucks", author=1))
    await env.cog.on_clean_message(message(env, "fucking fuck", author=2))
    embed, _ = await board(env, "fucks")
    assert embed.title == "Swear jar: fuck"
    assert embed.description == "1. <@2> · **2**\n2. <@1> · **1**"


async def test_leaders_name_a_regex_entry_exactly_as_listed(env):
    entry = r"re:fu+\W+ck"
    await seed(env.bot.db, 1, {entry: 2}, AT)
    embed, _ = await board(env, entry)
    assert embed.title == f"Swear jar: {entry}"
    assert embed.description == "1. <@1> · **2**"
    inter = leaders_interaction(env)
    await invoke(env.cog.swearers, env.cog, inter, r"re:fu+\w+ck")  # not casefolded
    ((text, _),) = inter.sent
    assert "doesn't count that word" in text


async def test_leaders_refuse_an_unknown_word_privately(env):
    inter = leaders_interaction(env)
    await invoke(env.cog.swearers, env.cog, inter, "puck")
    ((text, kwargs),) = inter.sent
    assert "doesn't count that word" in text and kwargs["ephemeral"] is True
    assert inter.response.deferred == []  # nothing public was started


async def test_leaders_empty_boards(env):
    embed, _ = await board(env)
    assert embed.description == "Nobody has sworn yet."
    embed, _ = await board(env, "damn")
    assert embed.description == "Nobody has said that one yet."


async def test_leaders_keep_a_word_wordlist_removed_since(env):
    await seed(env.bot.db, 1, {"crap": 2}, AT)  # counted before its removal
    embed, _ = await board(env, "crap")
    assert embed.description == "1. <@1> · **2**"


async def test_leaders_error_is_answered_privately(env, monkeypatch):
    monkeypatch.setattr(store, "leaders", AsyncMock(side_effect=sqlite3.OperationalError("x")))
    inter = leaders_interaction(env)
    await invoke(env.cog.swearers, env.cog, inter, None)
    inter.delete_original_response.assert_awaited_once()
    ((text, kwargs),) = inter.sent
    assert "try again" in text and kwargs["ephemeral"] is True


async def test_word_autocomplete_offers_counted_terms(env):
    await seed(env.bot.db, 1, {"fucking": 1, "fuck": 3, "shit": 5}, AT)
    inter = fake_interaction(client=env.bot)
    choices = await cog_mod.word_autocomplete(inter, "fu")
    assert [c.value for c in choices] == ["fuck", "fucking"]
    choices = await cog_mod.word_autocomplete(inter, "")
    assert [c.value for c in choices] == ["shit", "fuck", "fucking"]


async def test_word_autocomplete_offers_the_stored_term_for_a_variant(env):
    await env.cog.on_clean_message(message(env, "pricks fucks fucking fucking", author=1))
    inter = fake_interaction(client=env.bot)
    for typed in ("pri", "pr1", "prick", "pricks"):
        choices = await cog_mod.word_autocomplete(inter, typed)
        assert [c.value for c in choices] == ["pr1ck"], typed
    choices = await cog_mod.word_autocomplete(inter, "fucks")
    assert [c.value for c in choices] == ["fuck"]
    choices = await cog_mod.word_autocomplete(inter, "fuc")
    assert [c.value for c in choices] == ["fucking", "fuck"]  # most counted first


async def test_word_autocomplete_leaves_out_values_too_long_for_a_choice(env):
    long_entry = "re:" + "a" * CHOICE_NAME_MAX
    await seed(env.bot.db, 1, {long_entry: 9, "re:Fu\\W  ck": 1}, AT)
    inter = fake_interaction(client=env.bot)
    choices = await cog_mod.word_autocomplete(inter, "")
    assert [c.value for c in choices] == ["re:Fu\\W  ck"]
    assert [c.value for c in await cog_mod.word_autocomplete(inter, "re:Fu\\W")] == ["re:Fu\\W  ck"]
    assert await cog_mod.word_autocomplete(inter, "re:fu") == []
