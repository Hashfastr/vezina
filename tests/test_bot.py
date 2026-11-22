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
