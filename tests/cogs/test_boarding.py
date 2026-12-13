from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_role
from vezina.boarding import store
from vezina.cogs import boarding as cog_mod
from vezina.config import BoardingConfig, Config

NOW = datetime.now(UTC)
MSG = discord.utils.time_snowflake(NOW - timedelta(minutes=5))
AUTHOR = 7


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


def user(uid, bot=False):
    return SimpleNamespace(id=uid, bot=bot)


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
    guild.get_member = MagicMock(side_effect=lambda uid: author if uid == AUTHOR else None)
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
    for mid in (1, 2, 3):  # history: three posts with one reactor each
        await store.replace_reactions(db, mid, 10, [(50, "x")])
    return SimpleNamespace(
        cog=cog, db=db, guild=guild, source=source, board=board, board_msg=board_msg,
        message=message, reactions=reactions, sent=sent, minor=minor,
    )  # fmt: skip


def payload(uid, emoji="😂", *, bot=False, channel_id=10, message_id=MSG):
    return SimpleNamespace(
        guild_id=1,
        channel_id=channel_id,
        message_id=message_id,
        user_id=uid,
        member=SimpleNamespace(id=uid, bot=bot),
        message_author_id=AUTHOR,
        emoji=emoji,
    )


async def react(env, uid, emoji="😂", **kw):
    """A member reacts: Discord's list and the event, like the gateway."""
    for r in env.reactions:
        if r.emoji == emoji:
            r._users.append(user(uid, kw.get("bot", False)))
            r.count += 1
            break
    else:
        env.reactions.append(Reaction(emoji, [user(uid, kw.get("bot", False))]))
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
    assert copy["username"] == "Alice" and copy["avatar_url"] == "a.png"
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
    return await env.db.fetchall("SELECT * FROM board_reactions WHERE message_id > 3")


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
