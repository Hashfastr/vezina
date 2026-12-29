import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import LONG_AGO, fake_channel, fake_guild
from vezina.cogs import modlog as cog_mod
from vezina.config import Config, ParlaysConfig, WebConfig
from vezina.modlog.journal import Journal
from vezina.services.quiet_deletes import QuietDeletes


@pytest.fixture
def env(tmp_path):
    log_channel = fake_channel("mod-log", channel_id=77)
    guild = fake_guild(channels=[log_channel])
    bot: Any = SimpleNamespace(
        config=Config(),
        journal=Journal(tmp_path / "j.jsonl"),
        quiet_deletes=QuietDeletes(),
        user=SimpleNamespace(id=99),
        guilds=[guild],
        get_guild=lambda _: guild,
    )
    cog = cog_mod.ModLog(bot)
    return SimpleNamespace(cog=cog, bot=bot, guild=guild, channel=log_channel, path=tmp_path)


def journal(env) -> list[dict]:
    path = env.path / "j.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Named(SimpleNamespace):
    def __str__(self) -> str:
        return self.name


def message(content="hi", author_bot=False, mid=5):
    return SimpleNamespace(
        id=mid,
        channel=SimpleNamespace(id=10),
        author=Named(id=1, name="bob", bot=author_bot),
        content=content,
        attachments=[],
        created_at=LONG_AGO,
    )


def delete_payload(cached, mid=5):
    return SimpleNamespace(guild_id=1, channel_id=10, message_id=mid, cached_message=cached)


async def test_join_and_leave(env):
    member = Named(id=1, name="bob", bot=False, created_at=LONG_AGO, joined_at=LONG_AGO)
    await env.cog.on_member_join(member)
    await env.cog.on_member_remove(member)
    assert [r["kind"] for r in journal(env)] == ["join", "leave"]
    assert "📥 <@1> `bob` joined" in env.cog.pending[0]
    assert env.cog.pending[0].startswith("<t:")
    assert "📤 <@1> `bob` left" in env.cog.pending[1]


async def test_delete_is_logged_with_its_text(env):
    await env.cog.on_raw_message_delete(delete_payload(message("secret plan")))
    assert "🗑️ <@1> in <#10>: secret plan" in env.cog.pending[0]
    (row,) = journal(env)
    assert row["kind"] == "delete" and row["content"] == "secret plan" and row["quiet"] is False


async def test_deleted_link_is_reposted_defanged_and_journaled_raw(env):
    await env.cog.on_raw_message_delete(delete_payload(message("[hi](https://evil.gg)")))
    assert env.cog.pending[0].endswith(": hi (`https://evil[.]gg`)")
    assert journal(env)[0]["content"] == "[hi](https://evil.gg)"


async def test_quiet_delete_is_journaled_only(env):
    env.bot.quiet_deletes.add(5)
    await env.cog.on_raw_message_delete(delete_payload(message()))
    assert env.cog.pending == []
    assert journal(env)[0]["quiet"] is True


async def test_bot_and_uncached_deletes(env):
    await env.cog.on_raw_message_delete(delete_payload(message(author_bot=True)))
    await env.cog.on_raw_message_delete(delete_payload(None, mid=6))
    assert env.cog.pending == []
    (row,) = journal(env)
    assert row == {**row, "message_id": 6, "cached": False}


async def test_edit_journals_before_and_after(env):
    before, after = message("old"), message("new")
    await env.cog.on_raw_message_edit(
        SimpleNamespace(guild_id=1, message=after, cached_message=before)
    )
    same = SimpleNamespace(guild_id=1, message=after, cached_message=message("new"))
    await env.cog.on_raw_message_edit(same)  # an embed update: nothing
    (row,) = journal(env)
    assert (row["kind"], row["before"], row["after"]) == ("edit", "old", "new")
    assert env.cog.pending == []


async def test_bet_link_tokens_are_hidden_in_the_line_and_the_journal(env):
    env.bot.config = Config(
        parlays=ParlaysConfig(enabled=True),
        web=WebConfig(enabled=True, public_url="https://bets.example.com"),
    )
    token = "AbC-_0123456789abcdefg"
    shown = f"mine: https://bets.example.com/{token}"
    await env.cog.on_raw_message_delete(delete_payload(message(shown)))
    await env.cog.on_raw_message_edit(
        SimpleNamespace(guild_id=1, message=message(shown), cached_message=message("old"))
    )
    bulk = SimpleNamespace(
        guild_id=1, channel_id=10, message_ids={5}, cached_messages=[message(shown)]
    )
    await env.cog.on_raw_bulk_message_delete(bulk)
    assert "bets[.]example[.]com/hidden-bet-link" in env.cog.pending[0]
    rows = journal(env)
    assert [r["kind"] for r in rows] == ["delete", "edit", "bulk_delete"]
    assert token not in env.cog.pending[0] and token not in json.dumps(rows)
    assert rows[0]["content"] == "mine: https://bets.example.com/hidden-bet-link"


async def test_bulk_delete_journal_only(env):
    payload = SimpleNamespace(
        guild_id=1, channel_id=10, message_ids={3, 2}, cached_messages=[message("a")]
    )
    await env.cog.on_raw_bulk_message_delete(payload)
    (row,) = journal(env)
    assert row["message_ids"] == [2, 3] and row["messages"][0]["content"] == "a"
    assert env.cog.pending == []


def audit_entry(action, user_id=1, changes=(), extra=None, target_id=2, reason=None):
    return SimpleNamespace(
        action=getattr(discord.AuditLogAction, action),
        user_id=user_id,
        user=Named(id=user_id, name="mod"),
        _target_id=target_id,
        target=None,
        reason=reason,
        _changes=list(changes),
        extra=extra,
    )


async def test_audit_entries(env):
    until = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
    changes = [{"key": "communication_disabled_until", "new_value": until}]
    await env.cog.on_audit_log_entry_create(audit_entry("member_update", changes=changes))
    assert "🔇 <@1> timed out <@2> for" in env.cog.pending[0]
    roles = [{"key": "$add", "new_value": [{"id": "1", "name": "Junior"}]}]
    await env.cog.on_audit_log_entry_create(audit_entry("member_role_update", 99, roles))
    assert len(env.cog.pending) == 1  # the bot's role change: journal only
    rows = journal(env)
    assert rows[0]["action"] == "member_update" and rows[0]["actor"] == "mod"
    assert rows[1]["changes"] == []  # the age role is never journaled


def test_audit_entry_without_a_target():
    class NoTarget:  # discord.py: Object(id=None) raises for a channel entry with no target
        action = discord.AuditLogAction.channel_update
        user_id, reason, extra, _target_id, _changes = 1, None, None, None, []

        @property
        def target(self):
            raise TypeError("int() argument must be ... not 'NoneType'")

    assert cog_mod.audit_info(NoTarget()).target_id is None


async def test_audit_extra_channel_and_count(env):
    extra = SimpleNamespace(channel=SimpleNamespace(id=10), count=2)
    await env.cog.on_audit_log_entry_create(audit_entry("message_delete", extra=extra))
    assert "deleted 2 msg by <@2> in <#10>" in env.cog.pending[0]


async def test_flush_packs_lines_without_pings(env):
    env.cog.queue("one")
    env.cog.queue("two")
    await env.cog.post_pending()
    env.channel.send.assert_awaited_once()
    text = env.channel.send.await_args.args[0]
    assert text.count("\n") == 1 and text.endswith("two")
    kwargs = env.channel.send.await_args.kwargs
    assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    assert env.cog.pending == []


async def test_flush_keeps_lines_when_posting_fails(env):
    env.channel.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "x"))
    env.cog.queue("one")
    await env.cog.post_pending()
    assert len(env.cog.pending) == 1


async def test_flush_waits_for_the_channel(env):
    env.guild.text_channels.clear()
    env.cog.queue("one")
    await env.cog.post_pending()
    assert len(env.cog.pending) == 1


async def test_flush_skips_an_archived_mod_log(env):
    """After archiving #mod-log and /setup, lines go to the fresh #mod-log."""
    archived = fake_channel("mod-log", SimpleNamespace(name="Archive"), channel_id=78)
    env.guild.text_channels.insert(0, archived)
    env.cog.queue("one")
    await env.cog.post_pending()
    archived.send.assert_not_awaited()
    env.channel.send.assert_awaited_once()
    env.guild.text_channels.remove(env.channel)  # only the archived one: wait for /setup
    env.cog.queue("two")
    await env.cog.post_pending()
    archived.send.assert_not_awaited()
    assert len(env.cog.pending) == 1


async def test_unload_stops_the_loop_and_posts_the_last_batch(env, monkeypatch):
    """A shutdown (SIGTERM: bot.serve closes the bot, unloading every cog)
    must not drop what is still queued."""
    cancel = MagicMock()
    monkeypatch.setattr(env.cog.flush, "cancel", cancel)
    env.cog.queue("last words")
    await env.cog.cog_unload()
    cancel.assert_called_once()
    env.channel.send.assert_awaited_once()
    assert env.channel.send.await_args.args[0].endswith("last words")
    assert env.cog.pending == []


async def test_unload_survives_a_failing_last_post(env, monkeypatch):
    monkeypatch.setattr(env.cog.flush, "cancel", MagicMock())
    env.channel.send = AsyncMock(side_effect=RuntimeError("session closed"))
    env.cog.queue("one")
    await env.cog.cog_unload()  # logged, not raised: the rest of the shutdown goes on


def test_pending_is_bounded(env):
    for i in range(cog_mod.PENDING_MAX + 10):
        env.cog.queue(str(i))
    assert len(env.cog.pending) == cog_mod.PENDING_MAX
    assert env.cog.pending[-1].endswith(f" {cog_mod.PENDING_MAX + 9}")


async def test_audit_permission_step():
    guild: Any = SimpleNamespace(me=SimpleNamespace(guild_permissions=discord.Permissions.none()))
    assert "View Audit Log" in (await cog_mod.audit_permission_step(None, guild) or "")
    guild.me.guild_permissions = discord.Permissions(view_audit_log=True)
    assert await cog_mod.audit_permission_step(None, guild) is None
