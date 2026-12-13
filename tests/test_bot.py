from typing import Any

from vezina.bot import Vezina, cog_modules, make_intents
from vezina.config import Config


def test_intents():
    i = make_intents()
    assert i.members and i.message_content and i.reactions and i.guilds


def test_bot_holds_config():
    cfg = Config()
    assert Vezina(cfg).config is cfg


def test_cog_modules_are_namespaced():
    assert all(m.startswith("vezina.cogs.") for m in cog_modules())


def test_invite_url_has_bot_scope():
    from vezina.bot import invite_url

    url = invite_url(123)
    assert "client_id=123" in url and "scope=bot+applications.commands" in url


def test_guild_problem():
    from vezina.bot import guild_problem

    assert guild_problem(0, []) is None
    assert guild_problem(5, [5, 6]) is None
    problem = guild_problem(5, [6])
    assert problem is not None and "not a member" in problem


def test_invite_is_least_privilege():
    import discord

    from vezina.bot import BOT_PERMISSIONS, invite_url

    assert not BOT_PERMISSIONS.administrator
    assert f"permissions={BOT_PERMISSIONS.value}" in invite_url(1)
    assert discord.Permissions(manage_roles=True, manage_webhooks=True) <= BOT_PERMISSIONS
    assert BOT_PERMISSIONS.move_members  # exile drops members from voice


def _bot(guild_id=5):
    from vezina.bot import Vezina
    from vezina.config import BotConfig, Config

    return Vezina(Config(bot=BotConfig(guild_id=guild_id)))


def test_dispatch_drops_events_from_other_guilds(monkeypatch):
    from types import SimpleNamespace

    from discord.ext import commands

    seen = []
    monkeypatch.setattr(commands.Bot, "dispatch", lambda self, name, *a, **k: seen.append(name))
    bot = _bot()
    bot.dispatch("raw_reaction_add", SimpleNamespace(guild_id=6))
    bot.dispatch("message", SimpleNamespace(guild=SimpleNamespace(id=6)))
    assert seen == []
    bot.dispatch("raw_reaction_add", SimpleNamespace(guild_id=5))
    bot.dispatch("message", SimpleNamespace(guild=None))  # DMs pass
    bot.dispatch("ready")
    bot.dispatch("guild_join", SimpleNamespace(id=6))
    assert seen == ["raw_reaction_add", "message", "ready", "guild_join"]


async def test_leaves_other_guilds_only_once_home_is_confirmed(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    bot = _bot()
    other: Any = SimpleNamespace(id=6, name="x", leave=AsyncMock())  # duck-typed Guild
    monkeypatch.setattr(type(bot), "get_guild", lambda self, gid: None)
    await bot.on_guild_join(other)
    other.leave.assert_not_awaited()  # guild_id may be wrong: don't walk out
    monkeypatch.setattr(type(bot), "get_guild", lambda self, gid: SimpleNamespace(id=gid))
    await bot.on_guild_join(other)
    other.leave.assert_awaited_once()


def test_interactions_from_other_guilds_and_dms_never_reach_tree_or_views():
    """Components and modals go straight from the INTERACTION_CREATE parser to the
    view store (no Client.dispatch), so the guard must wrap that parser."""
    bot = _bot()
    parsers = bot._connection.parsers
    assert parsers["INTERACTION_CREATE"] != bot._connection.parse_interaction_create  # installed
    seen = []
    parsers["INTERACTION_CREATE"] = seen.append  # stands in for discord.py's parser
    bot.guard_interactions()
    parse = parsers["INTERACTION_CREATE"]
    button = {"type": 3, "data": {"custom_id": "gender:approve:1", "component_type": 2}}
    modal = {"type": 5, "data": {"custom_id": "m", "components": []}}
    command = {"type": 2, "data": {"name": "teammod"}}
    for payload in (button, modal, command):
        parse(payload)  # DM
        parse({**payload, "guild_id": "6"})
    assert seen == []
    parse({**button, "guild_id": "5"})
    assert seen == [{**button, "guild_id": "5"}]


async def test_tree_interaction_check_is_guild_locked():
    from types import SimpleNamespace

    bot = _bot()
    check = bot.tree.interaction_check
    inter: Any = SimpleNamespace(guild_id=5)  # duck-typed Interaction
    assert await check(inter)
    inter.guild_id = 6
    assert not await check(inter)
    inter.guild_id = None  # DM
    assert not await check(inter)


def test_interaction_allowed():
    from vezina.bot import interaction_allowed

    assert interaction_allowed(5, 5)
    assert not interaction_allowed(5, 6) and not interaction_allowed(5, None)
    assert interaction_allowed(0, None)  # no guild configured: nothing to lock to


async def test_on_ready_leaves_guilds_joined_while_offline(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    bot = _bot()
    home = SimpleNamespace(id=5, name="home", leave=AsyncMock())
    other = SimpleNamespace(id=6, name="x", leave=AsyncMock())
    monkeypatch.setattr(type(bot), "guilds", property(lambda self: [home, other]))
    monkeypatch.setattr(type(bot), "get_guild", lambda self, gid: home if gid == 5 else None)
    await bot.on_ready()
    other.leave.assert_awaited_once()
    home.leave.assert_not_awaited()


async def test_on_ready_only_logs_foreign_guilds_when_home_missing(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    bot = _bot()
    other = SimpleNamespace(id=6, name="x", leave=AsyncMock())
    monkeypatch.setattr(type(bot), "guilds", property(lambda self: [other]))
    monkeypatch.setattr(type(bot), "get_guild", lambda self, gid: None)
    await bot.on_ready()  # guild_id may be wrong: don't walk out
    other.leave.assert_not_awaited()


async def test_setup_hook_survives_sync_403(monkeypatch, tmp_path, caplog):
    from unittest.mock import AsyncMock, MagicMock

    import discord

    from vezina.bot import Vezina
    from vezina.config import BotConfig, Config

    bot = Vezina(Config(bot=BotConfig(guild_id=5, db_path=str(tmp_path / "v.sqlite3"))))
    monkeypatch.setattr("vezina.bot.cog_modules", lambda: [])
    forbidden = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Access")
    monkeypatch.setattr(bot.tree, "sync", AsyncMock(side_effect=forbidden))
    try:
        await bot.setup_hook()  # must not raise
    finally:
        await bot.db.close()
        await bot.nhl.close()
    assert "not a member of guild 5" in caplog.text and "oauth2/authorize" in caplog.text


def test_bot_paces_requests_by_retry_after():
    bot = Vezina(Config())
    trace = bot.http.http_trace
    assert trace is not None and bot.pacer.on_request_start in trace.on_request_start


def _interaction(done: bool) -> Any:
    from types import SimpleNamespace

    from tests.fakes import fake_interaction

    return fake_interaction(
        done=done, command=SimpleNamespace(name="x", _has_any_error_handlers=lambda: False)
    )


async def test_failed_command_is_logged_and_answered(caplog):
    from discord import app_commands

    from vezina.bot import COMMAND_FAILED

    bot = _bot()
    error = app_commands.AppCommandError("boom")
    fresh = _interaction(done=False)
    await bot.tree.on_error(fresh, error)
    fresh.response.send_message.assert_awaited_once_with(COMMAND_FAILED, ephemeral=True)
    assert "Ignoring exception in command 'x'" in caplog.text
    deferred = _interaction(done=True)  # "thinking…" until a followup arrives
    await bot.tree.on_error(deferred, error)
    deferred.followup.send.assert_awaited_once_with(COMMAND_FAILED, ephemeral=True)


async def test_failed_check_is_answered_once_and_not_logged(caplog):
    from discord import app_commands

    from vezina.bot import CHECK_FAILED

    bot = _bot()
    refused = _interaction(done=True)  # moderator_only already replied
    await bot.tree.on_error(refused, app_commands.CheckFailure())
    refused.followup.send.assert_not_awaited()
    silent = _interaction(done=False)  # e.g. has_permissions on /setup
    await bot.tree.on_error(silent, app_commands.MissingPermissions(["administrator"]))
    silent.response.send_message.assert_awaited_once_with(CHECK_FAILED, ephemeral=True)
    assert "Ignoring exception" not in caplog.text


async def test_answering_a_failed_command_survives_an_expired_interaction():
    from unittest.mock import AsyncMock, MagicMock

    import discord
    from discord import app_commands

    bot = _bot()
    gone = _interaction(done=True)
    gone.followup.send = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone"))
    await bot.tree.on_error(gone, app_commands.AppCommandError("boom"))  # must not raise


async def test_commands_with_their_own_error_handler_are_left_alone():
    from types import SimpleNamespace

    from discord import app_commands

    bot = _bot()
    handled = _interaction(done=False)
    handled.command = SimpleNamespace(name="x", _has_any_error_handlers=lambda: True)
    await bot.tree.on_error(handled, app_commands.AppCommandError("boom"))
    handled.response.send_message.assert_not_awaited()


def test_exiled_members_may_only_send_feedback():
    from types import SimpleNamespace

    from vezina.bot import exiled_from
    from vezina.config import Config

    cfg = Config()
    exiled = SimpleNamespace(roles=[SimpleNamespace(name="Exiled")])
    plain = SimpleNamespace(roles=[SimpleNamespace(name="Boston Bruins")])

    def inter(user, name):
        return SimpleNamespace(user=user, command=SimpleNamespace(qualified_name=name))

    assert exiled_from(cfg, inter(exiled, "stocks buy"))
    assert not exiled_from(cfg, inter(exiled, "feedback"))
    assert not exiled_from(cfg, inter(plain, "stocks buy"))
    assert not exiled_from(None, inter(exiled, "stocks buy"))
    assert not exiled_from(cfg, SimpleNamespace(user=exiled, command=None))  # buttons, modals
