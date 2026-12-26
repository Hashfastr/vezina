import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import FakeTarget, fake_interaction, invoke_checked, member
from vezina.cogs import skrum as cog_mod
from vezina.config import Config
from vezina.linkfix import store as linkfix_store
from vezina.skrum import store

NONE = discord.AllowedMentions.none().to_dict()


class FakeChannel(FakeTarget):
    """A channel with recent history, webhooks and per-role visibility."""

    def __init__(self, cid, name, history=()):
        super().__init__(name, cid=cid)
        self._history = list(history)
        self.create_webhook = AsyncMock(return_value=SimpleNamespace(url=f"https://hook/{cid}"))
        self.hidden_from: set[str] = set()  # role names that can't view the channel

    def permissions_for(self, role):
        return SimpleNamespace(view_channel=role.name not in self.hidden_from)

    async def history(self, limit, after, oldest_first=None):
        """As discord.py's: with `after`, oldest first unless told otherwise;
        `limit` messages from that end."""
        newest_first = oldest_first is False
        found = [m for m in self._history if m.created_at > after]
        for m in sorted(found, key=lambda m: m.created_at, reverse=newest_first)[:limit]:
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
    bot: Any = SimpleNamespace(
        db=db,
        config=Config(),
        guilds=[guild],
        get_guild=lambda _: guild,
        get_cog=lambda name: None,  # no Moderation cog: no VirusTotal checks
    )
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
    return fake_interaction(
        user=user or env.mod, guild=env.guild, channel=channel or env.general, client=env.bot
    )


async def run(env, inter, *members, minutes=15):
    """Run /skrum as Discord would: its checks (moderators only) first."""
    padded = [*members, None, None, None, None][:5]
    await invoke_checked(env.cog.skrum, env.cog, inter, *padded, minutes=minutes)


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


async def test_an_archived_skrum_namesake_is_not_used(env):
    """After archiving #skrum and /setup, members are moved to the live one."""
    archived = FakeChannel(19, "skrum")
    archived.category = SimpleNamespace(name="Archive")
    env.guild.text_channels.insert(0, archived)
    await run(env, interaction(env), env.a)
    archived.create_webhook.assert_not_awaited()
    assert env.send.await_args_list
    assert all(c.args[1] == "https://hook/20" for c in env.send.await_args_list)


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


async def test_members_are_muted_before_anything_moves(env):
    order = []
    set_permissions = env.general.set_permissions

    async def record_mute(obj, overwrite, reason):
        order.append(("mute", obj.id))
        await set_permissions(obj, overwrite, reason)

    env.general.set_permissions = record_mute
    env.send.side_effect = lambda *a, **k: order.append(("post", k["content"]))
    await run(env, interaction(env), env.a)
    assert order == [("mute", 2), ("post", "you're wrong")]


async def test_mute_refused_reports_and_moves_nothing(env):
    env.general.set_permissions = AsyncMock(
        side_effect=discord.Forbidden(MagicMock(status=403), "Missing Permissions")
    )
    inter = interaction(env)
    await run(env, inter, env.a)
    assert "Couldn't mute <@2>" in inter.followup.send.await_args.args[0]
    env.send.assert_not_awaited()
    # nothing was applied, so nothing is left for the expiry loop
    assert await store.all_mutes(env.db) == []


async def test_refused_notice_still_reports_the_move(env):
    env.skrum.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "no"))
    inter = interaction(env)
    await run(env, inter, env.a)
    assert "Moved 1 messages" in inter.followup.send.await_args.args[0]
    assert env.general.sent and env.reports.sent  # the other notices still went out


async def test_mute_refused_part_way_undoes_the_mutes_already_applied(env):
    real, a_sends = env.general.set_permissions, []

    async def refuse_b(obj, overwrite, reason):
        if obj.id == env.b.id:
            raise discord.Forbidden(MagicMock(status=403), "Missing Permissions")
        if obj.id == env.a.id:
            a_sends.append(None if overwrite is None else overwrite.send_messages)
        await real(obj, overwrite, reason)

    env.general.set_permissions = refuse_b
    inter = interaction(env)
    await run(env, inter, env.a, env.b)
    assert "Couldn't mute <@" in inter.followup.send.await_args.args[0]
    env.send.assert_not_awaited()
    assert a_sends == [False, None]  # muted, then lifted
    # a's applied mute is lifted, and neither is left muted for a move that didn't happen
    assert env.general.overwrites_for(env.a).send_messages is None
    assert await store.all_mutes(env.db) == []


async def test_undo_keeps_a_mute_from_an_earlier_skrum(env):
    later = datetime.now(UTC) + timedelta(hours=2)
    await store.set_mute(env.db, env.general.id, env.a.id, later)
    real = env.general.set_permissions

    async def refuse_b(obj, overwrite, reason):
        if obj.id == env.b.id:
            raise discord.Forbidden(MagicMock(status=403), "Missing Permissions")
        await real(obj, overwrite, reason)

    env.general.set_permissions = refuse_b
    await run(env, interaction(env), env.a, env.b)
    assert env.a.id in [u for _, u, _ in await store.all_mutes(env.db)]


async def test_a_busy_channel_moves_the_newest_messages(env, monkeypatch):
    """More messages in the window than are read: the newest move, not the oldest."""
    monkeypatch.setattr(cog_mod, "HISTORY_MAX", 2)
    env.general._history.append(msg(env.a, "my latest take", 10))
    inter = interaction(env)
    await run(env, inter, env.a)
    assert [c.kwargs["content"] for c in env.send.await_args_list] == ["my latest take"]


async def test_messages_whose_links_are_still_being_checked_stay_behind(env):
    """A link or file VirusTotal hasn't answered for yet isn't copied as a
    webhook's message (never checked): its message, or the link fixer's repost
    of it (checked as its original), stays in the channel."""
    pending = msg(env.a, "look https://evil.example/x", 80)
    hook = SimpleNamespace(id=777)
    repost = msg(hook, "see https://evil.example/y", 50, webhook_id=777)
    env.general._history += [pending, repost]
    await linkfix_store.add(env.db, repost.id, 4242, env.general.id, env.a.id)
    checking = {pending.id, 4242}  # 4242: the repost's original, deleted by the fixer
    moderation = SimpleNamespace(
        links_unchecked=AsyncMock(side_effect=lambda ids: checking & set(ids))
    )
    env.bot.get_cog = lambda name: moderation if name == "Moderation" else None
    inter = interaction(env)
    await run(env, inter, env.a)
    assert [c.kwargs["content"] for c in env.send.await_args_list] == ["you're wrong"]
    answer = inter.followup.send.await_args.args[0]
    assert "Moved 1 messages" in answer
    assert "2 left here: their links are still being checked" in answer
