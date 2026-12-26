from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_role
from vezina.boarding import rules, store
from vezina.cogs import boarding as cog_mod
from vezina.config import BoardingConfig, Config

NOW = datetime.now(UTC)
MSG = discord.utils.time_snowflake(NOW - timedelta(minutes=5))
AUTHOR = 7
HISTORY = [discord.utils.time_snowflake(NOW - timedelta(days=d)) for d in (3, 2, 1)]


async def got(db, message_id) -> store.Post:
    post = await store.get(db, message_id)
    assert post is not None
    return post


class Reaction:
    def __init__(self, emoji, users):
        self.emoji, self._users, self.count = emoji, users, len(users)

    def users(self):
        async def gen():
            for u in self._users:
                yield u

        return gen()


def user(uid, bot=False, days=30):
    """A member who reacts: `days` old on Discord and in the server."""
    since = NOW - timedelta(days=days)
    return SimpleNamespace(id=uid, bot=bot, created_at=since, joined_at=since)


def text_channel(name, cid, *, public=True, minors=True):
    ch = MagicMock(spec=discord.TextChannel)
    ch.id, ch.name, ch.category, ch.nsfw, ch.mention = cid, name, None, False, f"<#{cid}>"

    def perms(role):
        ok = public if role.name == "@everyone" else minors
        return discord.Permissions(view_channel=ok)

    ch.permissions_for = MagicMock(side_effect=perms)
    return ch


@pytest.fixture
async def env(db, monkeypatch):
    minor = fake_role("Junior", 3)
    source = text_channel("general", 10)
    board = text_channel("boarding", 20)
    board_msg = MagicMock()
    board_msg.delete = AsyncMock()
    board.get_partial_message = MagicMock(return_value=board_msg)
    author = SimpleNamespace(
        id=AUTHOR, bot=False, display_name="Alice", display_avatar=SimpleNamespace(url="a.png")
    )
    guild = MagicMock(spec=discord.Guild)
    guild.id, guild.filesize_limit = 1, 10_000_000
    guild.default_role = fake_role("@everyone", 1)
    guild.roles = [guild.default_role, minor]
    guild.text_channels = [source, board]
    channels = {10: source, 20: board}
    guild.get_channel_or_thread = MagicMock(side_effect=channels.get)
    members: dict[int, Any] = {AUTHOR: author}
    guild.get_member = MagicMock(side_effect=members.get)
    reactions: list[Reaction] = []
    message = SimpleNamespace(
        id=MSG,
        author=author,
        content="what a goal",
        attachments=[],
        stickers=[],
        embeds=[],
        reactions=reactions,
        created_at=NOW,
        jump_url="https://discord.com/channels/1/10/1",
        channel=source,
        webhook_id=None,
    )
    source.fetch_message = AsyncMock(return_value=message)
    sent: list[dict] = []

    async def send_webhook(_bot, _url, **kwargs):
        sent.append(kwargs)
        msg = MagicMock(id=900 + len(sent))
        msg.delete = AsyncMock()
        return msg

    monkeypatch.setattr(cog_mod, "send_webhook", AsyncMock(side_effect=send_webhook))
    monkeypatch.setattr(cog_mod, "channel_webhook", AsyncMock(return_value="https://hook"))
    config = Config(boarding=BoardingConfig(min_history=3, min_reactors=3))
    bot: Any = SimpleNamespace(db=db, config=config, get_guild=lambda _: guild, user=None)
    cog = cog_mod.Boarding(bot)
    for mid in HISTORY:  # history: three recent posts with one reactor each
        await store.replace_reactions(db, mid, 10, [(50, "x")])
    return SimpleNamespace(
        cog=cog, db=db, guild=guild, source=source, board=board, board_msg=board_msg,
        message=message, reactions=reactions, sent=sent, minor=minor, members=members,
    )  # fmt: skip


def payload(
    uid, emoji="😂", *, bot=False, days=30, channel_id=10, message_id=MSG, author_id=AUTHOR
):
    return SimpleNamespace(
        guild_id=1,
        channel_id=channel_id,
        message_id=message_id,
        user_id=uid,
        member=user(uid, bot, days),
        message_author_id=author_id,
        emoji=emoji,
    )


async def react(env, uid, emoji="😂", **kw):
    """A member reacts: Discord's list and the event, like the gateway."""
    who = env.members.setdefault(uid, user(uid, kw.get("bot", False), kw.get("days", 30)))
    for r in env.reactions:
        if r.emoji == emoji:
            r._users.append(who)
            r.count += 1
            break
    else:
        env.reactions.append(Reaction(emoji, [who]))
    await env.cog.on_raw_reaction_add(payload(uid, emoji, **kw))


async def test_boards_a_post_well_above_average_without_touching_it(env):
    await react(env, 101)
    await react(env, 102, "🔥")
    assert env.sent == []
    await react(env, 103)
    head, copy = env.sent
    assert head["username"] == "Vezina"
    assert head["content"].startswith("🛫 **3 people** reacted 😂 🔥")
    assert f"<@{AUTHOR}> in <#10>" in head["content"] and "[Jump](" in head["content"]
    assert copy["username"] == "Alice (boarded)" and copy["avatar_url"] == "a.png"
    assert copy["content"] == "what a goal"
    for sent in env.sent:
        assert sent["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    post = await got(env.db, MSG)
    assert post.boarded and (post.header_id, post.copy_id) == (901, 902)
    await react(env, 104)  # boarded once
    assert len(env.sent) == 2


async def test_one_member_many_emojis_counts_once(env):
    for emoji in ("😂", "🔥", "💀", "🚨"):
        await react(env, 101, emoji)
    await react(env, 102)
    assert env.sent == []
    assert (await got(env.db, MSG)).reactors == 2


async def test_author_and_bots_dont_count(env):
    await react(env, AUTHOR)
    await react(env, 900, bot=True)
    await react(env, 101)
    await react(env, 102)
    assert env.sent == []
    assert (await got(env.db, MSG)).reactors == 2


@pytest.mark.parametrize("kw", [{"public": False}, {"minors": False}])
async def test_restricted_channels_are_never_boarded(env, kw):
    hidden = text_channel("maple-leafs-general", 11, **kw)
    env.guild.get_channel_or_thread = MagicMock(return_value=hidden)
    for uid in (101, 102, 103, 104):
        await react(env, uid)
    assert env.sent == [] and await store.get(env.db, MSG) is None


async def test_boarding_itself_and_old_posts_are_skipped(env):
    env.guild.get_channel_or_thread = MagicMock(return_value=env.board)
    await env.cog.on_raw_reaction_add(payload(101, channel_id=20))
    old = discord.utils.time_snowflake(NOW - timedelta(days=8))
    env.guild.get_channel_or_thread = MagicMock(return_value=env.source)
    await env.cog.on_raw_reaction_add(payload(101, message_id=old))
    assert await db_rows(env) == []


async def db_rows(env):
    return await env.db.fetchall(
        "SELECT * FROM board_reactions WHERE message_id NOT IN (?, ?, ?)", HISTORY
    )


async def test_discord_recount_wins(env):
    await react(env, 101)
    await react(env, 102)
    env.reactions[0]._users.pop()  # a removal the bot missed
    await react(env, 103)
    assert env.sent == []
    post = await got(env.db, MSG)
    assert post.reactors == 2 and not post.boarded


async def test_failed_copy_retracts_header_and_retries_later(env, monkeypatch):
    calls = []

    async def send(_bot, _url, **kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            raise discord.HTTPException(MagicMock(status=500), "boom")
        msg = MagicMock(id=900 + len(calls))
        msg.delete = AsyncMock()
        return msg

    monkeypatch.setattr(cog_mod, "send_webhook", AsyncMock(side_effect=send))
    for uid in (101, 102, 103):
        await react(env, uid)
    assert len(calls) == 2
    assert not (await got(env.db, MSG)).boarded
    await react(env, 104)  # next reaction tries again
    assert len(calls) == 4 and (await got(env.db, MSG)).boarded


async def test_deleting_the_original_removes_its_boarding_posts(env):
    for uid in (101, 102, 103):
        await react(env, uid)
    deleted = SimpleNamespace(guild_id=1, message_id=MSG)
    await env.cog.on_raw_message_delete(deleted)
    assert [c.args for c in env.board.get_partial_message.call_args_list] == [(901,), (902,)]
    assert env.board_msg.delete.await_count == 2
    assert await store.get(env.db, MSG) is None


async def test_an_archived_boarding_namesake_is_not_used(env):
    """After archiving #boarding and /setup, posts are boarded to (and removed
    from) the live one."""
    archived = text_channel("boarding", 19)
    archived.category = SimpleNamespace(name="Archive")
    env.guild.text_channels.insert(0, archived)
    for uid in (101, 102, 103):
        await react(env, uid)
    webhook_for: Any = cog_mod.channel_webhook  # the env's AsyncMock
    assert webhook_for.await_args.args[2] is env.board
    await env.cog.on_raw_message_delete(SimpleNamespace(guild_id=1, message_id=MSG))
    archived.get_partial_message.assert_not_called()
    assert env.board_msg.delete.await_count == 2


async def test_reaction_removal_and_clear(env):
    await react(env, 101)
    await react(env, 102, "🔥")
    await env.cog.on_raw_reaction_remove(payload(101))
    assert (await got(env.db, MSG)).reactors == 1
    await env.cog.on_raw_reaction_clear(SimpleNamespace(message_id=MSG))
    assert (await got(env.db, MSG)).reactors == 0


async def test_disabled(env):
    env.cog.bot.config = Config(boarding=BoardingConfig(enabled=False))
    await react(env, 101)
    assert await db_rows(env) == []


async def test_prune_forgets_old_reactors(env):
    old = discord.utils.time_snowflake(NOW - timedelta(days=30))
    await store.add_reaction(env.db, old, 10, 101, "😂")
    await env.cog.prune.coro(env.cog)
    assert await env.db.fetchall("SELECT * FROM board_reactions WHERE message_id = ?", (old,)) == []


async def test_new_accounts_and_new_members_dont_count(env):
    await react(env, 101)
    await react(env, 102)
    await react(env, 103, days=1)  # a fresh alt: neither its event nor the recount count it
    assert env.sent == [] and (await got(env.db, MSG)).reactors == 2
    await react(env, 104)  # the recount leaves the alt out too
    assert len(env.sent) == 2
    assert env.sent[0]["content"].startswith("🛫 **3 people**")


async def test_old_posts_ignore_removals_so_their_score_stays_in_the_average(env):
    old = discord.utils.time_snowflake(NOW - timedelta(days=8))
    await store.replace_reactions(env.db, old, 10, [(101, "x"), (102, "x")])
    await env.cog.prune.coro(env.cog)  # who reacted is forgotten, the score kept
    await env.cog.on_raw_reaction_remove(payload(101, "x", message_id=old))
    await env.cog.on_raw_reaction_clear(SimpleNamespace(message_id=old))
    await env.cog.on_raw_reaction_clear_emoji(SimpleNamespace(message_id=old, emoji="x"))
    assert (await got(env.db, old)).reactors == 2


async def test_average_only_covers_recent_posts(env):
    await env.db.execute("DELETE FROM board_posts")
    long_ago = NOW - timedelta(days=rules.STATS_WINDOW_DAYS + 1)
    for minutes in (1, 2, 3):  # enough history, but all outside the window
        mid = discord.utils.time_snowflake(long_ago - timedelta(minutes=minutes))
        await store.replace_reactions(env.db, mid, 10, [(50, "x")])
    for uid in (101, 102, 103, 104):
        await react(env, uid)
    assert env.sent == []


async def test_posts_by_vezina_or_bots_arent_scored(env):
    env.cog.bot.user = SimpleNamespace(id=AUTHOR + 1)
    env.members[AUTHOR + 2] = user(AUTHOR + 2, bot=True)
    for author_id in (AUTHOR + 1, AUTHOR + 2):  # Vezina's role selectors, another bot
        await env.cog.on_raw_reaction_add(payload(101, author_id=author_id))
    assert await db_rows(env) == []


async def test_webhook_posts_are_dropped_once_fetched(env):
    env.message.author = SimpleNamespace(id=555, bot=True)
    env.message.webhook_id = 555
    for uid in (101, 102, 103):
        await react(env, uid, author_id=555)
    assert env.sent == [] and await store.get(env.db, MSG) is None


async def test_link_fixer_reposts_are_boarded_as_their_member(env, monkeypatch):
    monkeypatch.setattr(cog_mod.linkfix_store, "author_of", AsyncMock(return_value=AUTHOR))
    env.message.author = SimpleNamespace(id=555, bot=True)
    env.message.webhook_id = 555
    await react(env, AUTHOR, author_id=555)  # the member's own repost: doesn't count
    for uid in (101, 102, 103):
        await react(env, uid, author_id=555)
    head, copy = env.sent
    assert head["content"].startswith("🛫 **3 people**") and f"<@{AUTHOR}>" in head["content"]
    assert copy["username"] == "Alice (boarded)"
