"""The one guild the bot serves: its live (not parked) channels, and waiting
for its cache to show an edit."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import discord

from vezina import names


def main_guild(bot: Any) -> Any:
    """The configured guild (bot.guild_id), else the first guild joined; None if none."""
    gid = bot.config.bot.guild_id
    if gid:
        return bot.get_guild(gid)
    return bot.guilds[0] if bot.guilds else None


def parked(category: Any) -> bool:
    """Whether channels in `category` are set aside: Archive, or Legacy (the
    server's old channels /cutover hid)."""
    return names.is_parked_category(getattr(category, "name", None))


def live_channels(guild: discord.Guild) -> list[discord.abc.GuildChannel]:
    """Non-category channels outside Archive and Legacy. Archived channels count
    as removed, so /setup recreates a fresh channel instead of un-archiving the
    old one; a Legacy #old-hockey-general is never mistaken for #hockey-general."""
    return [
        ch
        for ch in guild.channels
        if not isinstance(ch, discord.CategoryChannel) and not parked(ch.category)
    ]


def live_text_channels(guild: Any) -> list[Any]:
    """`guild`'s text channels outside Archive and Legacy. Archiving (and /cutover)
    parks a channel there under its old name and /setup makes a fresh one, so a
    lookup by name alone could pick the mods-only parked copy."""
    return [c for c in guild.text_channels if not parked(c.category)]


def live_text_channel(guild: Any, name: str) -> Any | None:
    """The text channel called `name`, never a parked namesake; None if missing.
    A renamed channel /setup hasn't renamed yet is found under its former name
    (names.FORMER_NAMES)."""
    by_name = {c.name: c for c in reversed(live_text_channels(guild))}  # first wins
    for candidate in (name, *names.FORMER_NAMES.get(name, ())):
        if candidate in by_name:
            return by_name[candidate]
    return None


def approvals_channel(guild: Any) -> Any | None:
    """#mod-approvals (team GIFs), never a parked namesake."""
    return live_text_channel(guild, names.MOD_APPROVALS)


async def cache_shows(check: Callable[[], bool], tries: int = 40, delay: float = 0.25) -> bool:
    """Wait until `check()` holds of the guild cache: Discord confirms an edit
    before its gateway event updates the cache. False if it never does."""
    for attempt in range(tries):
        if check():
            return True
        if attempt < tries - 1:
            await asyncio.sleep(delay)
    return False
