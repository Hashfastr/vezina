from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_category, fake_channel, fake_guild, fake_interaction, invoke
from vezina.cogs import cutover as cog_mod
from vezina.config import Config
from vezina.cutover import store


def applied(channel):
    """edit() that changes the fake at once, as the gateway cache would."""

    async def edit(**kwargs):
        if "name" in kwargs:
            channel.name = kwargs["name"]
        if "category" in kwargs:
            channel.category = kwargs["category"]

    return edit


_cat_ids = iter(range(900, 999))


def new_category(name, **kwargs):
    category = fake_category(name)
    category.id = next(_cat_ids)
    category.channels = []
    return category


@pytest.fixture
async def env(db, monkeypatch):
    old = fake_category("Old")
    chat = fake_channel("chat", old, channel_id=1)
    general = fake_channel("general", old, channel_id=2)
    old.channels = [chat, general]

    async def delete(**_):  # Discord moves the children out; the cache shows None
        for ch in old.channels:
            if ch.category is old:
                ch.category = None

    old.delete = AsyncMock(side_effect=delete)
    for ch in (chat, general):
        ch.edit.side_effect = applied(ch)
    guild = fake_guild(categories=[old], channels=[chat, general])
    guild.create_category.side_effect = new_category
    bot: Any = SimpleNamespace(db=db, config=Config(), get_cog=lambda _: None)
    setup = AsyncMock(return_value="**Setup complete**")
    monkeypatch.setattr(cog_mod, "run_setup", setup)
    return SimpleNamespace(
        bot=bot, guild=guild, old=old, chat=chat, general=general, setup=setup, cog=None
    )


async def test_run_hides_renames_deletes_and_sets_up(env):
    await store.set_mapping(env.bot.db, env.chat.id, "general")
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)

    env.chat.edit.assert_awaited_once()
    assert env.chat.edit.await_args.kwargs["name"] == "general"
    kwargs = env.general.edit.await_args.kwargs
    assert kwargs["name"] == "old-general" and kwargs["sync_permissions"] is True
    assert env.guild.create_category.await_args.args == ("Legacy",)
    env.old.delete.assert_awaited_once()
    assert env.chat.category is None  # left the deleted category; /setup moves it home
    env.setup.assert_awaited_once()
    assert "Kept with history: 1" in lines and "Hidden in Legacy: 1" in lines
    assert await store.mapping(env.bot.db) == {}  # done: a rerun doesn't rename again
    row = await env.bot.db.fetchone("SELECT * FROM legacy_channels WHERE channel_id = 2")
    assert row is not None and row["name"] == "general" and row["category"] == "Old"


async def test_failed_move_is_reported_and_keeps_the_category(env):
    env.general.edit.side_effect = discord.Forbidden(MagicMock(status=403), "no access")
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)
    assert any("#general not hidden" in line for line in lines)
    env.old.delete.assert_not_awaited()


async def test_stale_cache_skips_setup(env, monkeypatch):
    env.general.edit.side_effect = None  # Discord accepted it; the cache never shows it
    monkeypatch.setattr(cog_mod.asyncio, "sleep", AsyncMock())
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)
    assert "run /setup in a minute" in lines[-1]
    env.setup.assert_not_awaited()


async def test_legacy_shelf_opens_a_second_category_when_full(env):
    full = fake_category("Legacy")
    full.channels = [object()] * 50
    env.guild.categories.append(full)
    shelf = cog_mod.LegacyShelf(env.guild, None)
    category = await shelf.take()
    assert env.guild.create_category.await_args.args == ("Legacy 2",)
    assert category.name == "Legacy 2"


async def test_map_validates_kind_and_name(env):
    cog = cog_mod.Cutover(env.bot)
    i = fake_interaction(guild=env.guild)
    await invoke(cog.map_channel, cog, i, env.chat, "nope")
    assert "isn't a Vezina channel" in i.sent[-1][0]
    i = fake_interaction(guild=env.guild)
    await invoke(cog.map_channel, cog, i, env.chat, "vc-chat-1")
    assert "is a voice channel" in i.sent[-1][0]
    i = fake_interaction(guild=env.guild)
    await invoke(cog.map_channel, cog, i, env.chat, "#general")
    assert await store.mapping(env.bot.db) == {1: "general"}


async def test_run_without_confirm_only_shows_the_plan(env):
    cog = cog_mod.Cutover(env.bot)
    i = fake_interaction(guild=env.guild)
    await invoke(cog.run, cog, i, False)
    assert "confirm:True" in i.sent[-1][0]
    env.setup.assert_not_awaited()
    env.chat.edit.assert_not_awaited()


async def test_mapping_store_moves_a_target(db):
    await store.set_mapping(db, 1, "general")
    await store.set_mapping(db, 2, "general")
    await store.set_mapping(db, 2, "memes")
    await store.set_mapping(db, 3, "general")
    assert await store.mapping(db) == {2: "memes", 3: "general"}
    assert await store.remove_mapping(db, 3) and not await store.remove_mapping(db, 3)
