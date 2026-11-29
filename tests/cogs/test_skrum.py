import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from vezina.cogs import skrum as cog_mod
from vezina.config import Config
from vezina.linkfix import store as linkfix_store
from vezina.skrum import store

NONE = discord.AllowedMentions.none().to_dict()


def member(uid, *roles, bot=False):
    return SimpleNamespace(
        id=uid,
        bot=bot,
        roles=[SimpleNamespace(name=r) for r in roles],
        mention=f"<@{uid}>",
        display_name=f"user{uid}",
        display_avatar=SimpleNamespace(url=f"https://avatar/{uid}"),
        guild_permissions=SimpleNamespace(manage_guild=False),
    )


class FakeChannel:
    def __init__(self, cid, name, history=()):
        self.id, self.name, self.mention = cid, name, f"#{name}"
        self.overwrites, self.sent, self._history = {}, [], list(history)
        self.create_webhook = AsyncMock(return_value=SimpleNamespace(url=f"https://hook/{cid}"))
        self.category = None
        self.hidden_from: set[str] = set()  # role names that can't view the channel

    def permissions_for(self, role):
        return SimpleNamespace(view_channel=role.name not in self.hidden_from)

    def overwrites_for(self, obj):
        return self.overwrites.get(obj.id, discord.PermissionOverwrite())

    async def set_permissions(self, obj, overwrite, reason):
        if overwrite is None:
            self.overwrites.pop(obj.id, None)
        else:
            self.overwrites[obj.id] = overwrite

    async def send(self, content, allowed_mentions=None):
        self.sent.append((content, allowed_mentions))

    async def history(self, limit, after):
        for m in self._history:
            if m.created_at >= after:
                yield m


_msg_ids = iter(range(5000, 100_000))


def msg(author, content, ago_s, attachments=(), webhook_id=None):
    created = discord.utils.utcnow() - timedelta(seconds=ago_s)
    return SimpleNamespace(
        id=next(_msg_ids),
        webhook_id=webhook_id,
        author=author,
        content=content,
        created_at=created,
        attachments=[SimpleNamespace(url=u) for u in attachments],
    )


@pytest.fixture
async def env(db, monkeypatch):
    mod, a, b, c = member(1, "Moderator"), member(2), member(3), member(4)
    history = [
        msg(a, "you're wrong", 200),
        msg(c, "bystander", 150),
        msg(b, "no YOU", 100, ["https://cdn/x.png"]),
        msg(a, "old take", 600),  # outside the 5-minute window
    ]
    general = FakeChannel(10, "general", history)
    skrum = FakeChannel(20, "skrum")
    reports = FakeChannel(30, "mod-reports")
    guild = SimpleNamespace(
        default_role=SimpleNamespace(name="@everyone"),
        roles=[SimpleNamespace(name="Junior")],
        text_channels=[general, skrum, reports],
        get_channel={10: general, 20: skrum}.get,
        get_member={1: mod, 2: a, 3: b, 4: c}.get,
    )
    bot: Any = SimpleNamespace(db=db, config=Config(), guilds=[guild], get_guild=lambda _: guild)
    send = AsyncMock()
    monkeypatch.setattr(cog_mod, "send_webhook", send)
    return SimpleNamespace(
        cog=cog_mod.Skrum(bot),
        bot=bot,
        guild=guild,
        general=general,
        skrum=skrum,
        reports=reports,
        send=send,
        mod=mod,
        a=a,
        b=b,
        c=c,
        db=db,
    )


def interaction(env, user=None, channel=None):
    inter = SimpleNamespace(user=user or env.mod, guild=env.guild, channel=channel or env.general)
    inter.response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
    inter.followup = SimpleNamespace(send=AsyncMock())
    return inter


async def run(env, inter, *members, minutes=15):
    padded = [*members, None, None, None, None][:5]
    await env.cog.skrum.callback(env.cog, inter, *padded, minutes=minutes)


async def test_link_fixer_reposts_move_as_the_members(env):
    """In repost mode the member's message is a webhook copy; it still moves as theirs."""
    hook = SimpleNamespace(id=777)  # the webhook posts under its own id
    repost = msg(hook, "see https://fxtwitter.com/x/status/1", 50, webhook_id=777)
    stranger = msg(hook, "someone else's webhook post", 40, webhook_id=777)
    env.general._history += [repost, stranger]
    await linkfix_store.add(env.db, repost.id, 1, env.general.id, env.a.id)
    await run(env, interaction(env), env.a)
    contents = [c.kwargs["content"] for c in env.send.await_args_list]
    assert contents == ["you're wrong", "see https://fxtwitter.com/x/status/1"]
    assert env.send.await_args_list[1].kwargs["username"] == "user2 (moved)"


async def test_bump_moves_mutes_and_pings(env):
    inter = interaction(env)
    await run(env, inter, env.a, env.b, env.a)  # duplicate ignored

    calls = env.send.await_args_list
    assert [c.kwargs["content"] for c in calls] == ["you're wrong", "no YOU\nhttps://cdn/x.png"]
    assert calls[0].args[1] == "https://hook/20"
    assert all(c.kwargs["wait"] is True for c in calls)
    assert calls[0].kwargs["username"] == "user2 (moved)"
    assert calls[1].kwargs["avatar_url"] == "https://avatar/3"
    assert all(c.kwargs["allowed_mentions"].to_dict() == NONE for c in calls)
    assert json.loads(await env.db.kv_get(store.WEBHOOK_KEY)) == {
        "url": "https://hook/20",
        "channel_id": 20,
    }

    for m in (env.a, env.b):
        assert env.general.overwrites[m.id].send_messages is False
    assert env.c.id not in env.general.overwrites
    mutes = await store.all_mutes(env.db)
    assert sorted((c, u) for c, u, _ in mutes) == [(10, 2), (10, 3)]

    ((ping, allowed),) = env.skrum.sent
    assert ping.startswith("🥊 <@2> <@3>: take it here.") and "2 messages" in ping
    assert {u.id for u in allowed.users} == {2, 3} and allowed.everyone is False
    ((note, quiet),) = env.general.sent
    assert "moved to #skrum" in note and quiet.to_dict() == NONE
    assert "bumped <@2> <@3>" in env.reports.sent[0][0]
    assert "Moved 2 messages" in inter.followup.send.await_args.args[0]


async def test_reuses_webhook_and_recreates_when_gone(env):
    stored = json.dumps({"url": "https://hook/old", "channel_id": 20})
    await env.db.kv_set(store.WEBHOOK_KEY, stored)
    gone = discord.NotFound(MagicMock(status=404, reason="x"), "gone")
    env.send.side_effect = [gone, None]
    await run(env, interaction(env), env.a)
    urls = [c.args[1] for c in env.send.await_args_list]
    assert urls == ["https://hook/old", "https://hook/20"]
    assert json.loads(await env.db.kv_get(store.WEBHOOK_KEY))["url"] == "https://hook/20"


async def test_webhook_of_an_archived_skrum_is_replaced(env):
    """#skrum archived and recreated: the old webhook still points at the archived copy."""
    old = json.dumps({"url": "https://hook/archived", "channel_id": 999})
    await env.db.kv_set(store.WEBHOOK_KEY, old)
    await run(env, interaction(env), env.a)
    assert all(c.args[1] == "https://hook/20" for c in env.send.await_args_list)


@pytest.mark.parametrize(
    ("who", "where", "target", "expected"),
    [
        ("a", "general", "b", "Only server moderators"),
        ("mod", "skrum", "a", "already in #skrum"),
        ("mod", "general", "mod", "yourself"),
        ("mod", "general", "bot", "Bots"),
    ],
)
async def test_refusals(env, who, where, target, expected):
    env.bot_member = member(9, bot=True)
    users = {"a": env.a, "mod": env.mod, "b": env.b, "bot": env.bot_member}
    inter = interaction(env, users[who], getattr(env, where))
    await run(env, inter, users[target])
    assert expected in inter.response.send_message.await_args.args[0]
    env.send.assert_not_awaited()
    assert env.general.overwrites == {}


async def test_refuses_without_skrum_channel_and_in_threads(env):
    env.guild.text_channels = [env.general]
    inter = interaction(env)
    await run(env, inter, env.a)
    assert "doesn't exist" in inter.response.send_message.await_args.args[0]

    env.guild.text_channels = [env.general, env.skrum]
    thread = SimpleNamespace(id=99)  # no set_permissions: not a real channel
    inter = interaction(env, channel=thread)
    await run(env, inter, env.a)
    assert "not a thread" in inter.response.send_message.await_args.args[0]


async def test_expiry_lifts_and_setup_restores(env):
    past = datetime.now(UTC) - timedelta(minutes=1)
    future = datetime.now(UTC) + timedelta(minutes=10)
    await cog_mod.set_channel_muted(env.general, env.a, muted=True)
    await store.set_mute(env.db, 10, 2, past)
    await store.set_mute(env.db, 10, 3, future)

    await env.cog.expire_mutes.coro(env.cog)
    assert env.a.id not in env.general.overwrites
    assert [(c, u) for c, u, _ in await store.all_mutes(env.db)] == [(10, 3)]

    assert await cog_mod.restore_mutes_step(env.bot, env.guild) == "Skrum mutes restored: 1"
    assert env.general.overwrites[env.b.id].send_messages is False
    # restoring again finds the mute in place: no request
    env.general.set_permissions = AsyncMock()
    await cog_mod.restore_mutes_step(env.bot, env.guild)
    await cog_mod.set_channel_muted(env.general, env.a, muted=False)  # not muted
    env.general.set_permissions.assert_not_awaited()


def test_setup_step_declared():
    assert cog_mod.Skrum.setup_steps == ((55, cog_mod.restore_mutes_step),)


async def test_ping_comes_after_every_repost_in_order(env):
    log = []
    env.send.side_effect = lambda *a, **kw: log.append(("repost", kw["content"]))
    original_send = env.skrum.send

    async def send(content, allowed_mentions=None):
        log.append(("ping", content[0]))
        await original_send(content, allowed_mentions)

    env.skrum.send = send
    await run(env, interaction(env), env.b, env.a)
    assert log == [
        ("repost", "you're wrong"),
        ("repost", "no YOU\nhttps://cdn/x.png"),
        ("ping", "🥊"),
    ]


async def test_expiry_strips_overwrite_of_member_who_left(env):
    from datetime import UTC, datetime

    from vezina.skrum import store as skrum_store

    env.general.overwrites[77] = discord.PermissionOverwrite(send_messages=False)
    await skrum_store.set_mute(env.db, 10, 77, datetime.now(UTC) - timedelta(seconds=1))
    env.bot.fetch_user = AsyncMock(return_value=SimpleNamespace(id=77))  # not a member any more
    await env.cog.expire_mutes.coro(env.cog)
    assert 77 not in env.general.overwrites  # no mute waiting for their rejoin
    assert await skrum_store.all_mutes(env.db) == []


async def test_skrum_expiry_keeps_running_team_mute(env):
    from datetime import UTC, datetime

    from vezina.skrum import store as skrum_store
    from vezina.teammods import store as tm_store

    env.general.category = SimpleNamespace(name="Toronto Maple Leafs")
    env.general.overwrites[2] = discord.PermissionOverwrite(send_messages=False)
    now = datetime.now(UTC)
    await skrum_store.set_mute(env.db, 10, 2, now - timedelta(seconds=1))
    await tm_store.set_mute(env.db, "TOR", 2, now + timedelta(hours=1))
    await env.cog.expire_mutes.coro(env.cog)
    assert env.general.overwrites[2].send_messages is False  # team mute still applies
    assert await skrum_store.all_mutes(env.db) == []


@pytest.mark.parametrize("hidden_from", [{"@everyone"}, {"Junior"}])
async def test_refuses_channels_more_restricted_than_skrum(env, hidden_from):
    env.general.hidden_from = hidden_from  # e.g. staff channel / freaky-memes
    inter = interaction(env)
    await run(env, inter, env.a)
    assert "more restricted" in inter.response.send_message.await_args.args[0]
    env.send.assert_not_awaited()


async def test_team_channels_may_use_skrum(env):
    env.general.hidden_from = {"@everyone"}
    env.general.category = SimpleNamespace(name="Toronto Maple Leafs")
    inter = interaction(env)
    await run(env, inter, env.a)
    env.send.assert_awaited()


async def test_a_rejected_repost_does_not_stop_the_rest_or_the_mutes(env):
    rejected = discord.HTTPException(MagicMock(status=400, reason="x"), "bad")
    env.send.side_effect = [rejected, None]
    inter = interaction(env)
    await run(env, inter, env.a, env.b)
    assert env.send.await_count == 2
    assert env.general.overwrites[env.a.id].send_messages is False
    assert "1 couldn't be reposted" in inter.followup.send.await_args.args[0]


async def test_webhook_deleted_mid_repost_resumes_without_duplicates(env):
    stored = json.dumps({"url": "https://hook/old", "channel_id": 20})
    await env.db.kv_set(store.WEBHOOK_KEY, stored)
    gone = discord.NotFound(MagicMock(status=404, reason="x"), "gone")
    env.send.side_effect = [None, gone, None]  # first post lands, then the webhook vanishes
    inter = interaction(env)
    await run(env, inter, env.a, env.b)
    sent = [(c.args[1], c.kwargs["content"]) for c in env.send.await_args_list]
    assert sent == [
        ("https://hook/old", "you're wrong"),
        ("https://hook/old", "no YOU\nhttps://cdn/x.png"),
        ("https://hook/20", "no YOU\nhttps://cdn/x.png"),
    ]
    assert "Moved 2 messages" in inter.followup.send.await_args.args[0]


async def test_stage_channel_mute_denies_voice_too():
    stage = MagicMock(spec=discord.StageChannel)
    stage.overwrites_for.return_value = discord.PermissionOverwrite()
    stage.set_permissions = AsyncMock()
    who = member(2)
    await cog_mod.set_channel_muted(stage, who, muted=True)
    overwrite = stage.set_permissions.await_args.kwargs["overwrite"]
    assert overwrite.send_messages is False
    assert overwrite.speak is False and overwrite.connect is False
