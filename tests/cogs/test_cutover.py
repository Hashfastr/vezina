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


async def test_run_renames_in_place_and_hides_nothing(env):
    await store.set_mapping(env.bot.db, env.chat.id, "general")
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)

    env.chat.edit.assert_awaited_once()
    assert env.chat.edit.await_args.kwargs["name"] == "general"
    # the old #general only gets out of the new one's way: same place, same permissions
    assert env.general.edit.await_args.kwargs == {"name": "old-general", "reason": cog_mod.REASON}
    assert env.general.category is env.old
    env.guild.create_category.assert_not_awaited()  # no Legacy
    env.old.delete.assert_not_awaited()  # still holds #old-general
    env.setup.assert_awaited_once()
    assert "Kept with history: 1" in lines
    assert "Renamed out of the way (left in place): 1" in lines
    assert await store.mapping(env.bot.db) == {}  # done: a rerun doesn't rename again


async def test_category_emptied_by_mapping_is_deleted(env):
    await store.set_mapping(env.bot.db, env.chat.id, "general")
    await store.set_mapping(env.bot.db, env.general.id, "memes")
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)
    env.old.delete.assert_awaited_once()
    assert env.chat.category is None  # left the deleted category; /setup moves it home
    assert "Old categories deleted: 1" in lines


async def test_unmapped_channels_are_left_alone(env):
    lounge = fake_channel("lounge", env.old, channel_id=3)
    env.old.channels.append(lounge)
    env.guild.channels.append(lounge)
    p = await cog_mod.current_plan(env.bot, env.guild)
    assert p.left_alone == 2 and [r.id for r in p.renamed] == [env.general.id]
    lines = await cog_mod.execute(env.bot, env.guild, p)
    lounge.edit.assert_not_awaited()
    env.chat.edit.assert_not_awaited()
    assert "Left as they are: 2" in lines


async def test_failed_rename_is_reported_and_keeps_the_category(env):
    env.general.edit.side_effect = discord.Forbidden(MagicMock(status=403), "no access")
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)
    assert any("#general not renamed to #old-general" in line for line in lines)
    env.old.delete.assert_not_awaited()


async def test_stale_cache_skips_setup(env, monkeypatch):
    env.general.edit.side_effect = None  # Discord accepted it; the cache never shows it
    monkeypatch.setattr(cog_mod.asyncio, "sleep", AsyncMock())
    p = await cog_mod.current_plan(env.bot, env.guild)
    lines = await cog_mod.execute(env.bot, env.guild, p)
    assert "run /setup in a minute" in lines[-1]
    env.setup.assert_not_awaited()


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
