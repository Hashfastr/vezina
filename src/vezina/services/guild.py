"""The one guild the bot serves."""

from __future__ import annotations

from typing import Any


def main_guild(bot: Any) -> Any:
    """The configured guild (bot.guild_id), else the first guild joined; None if none."""
    gid = bot.config.bot.guild_id
    if gid:
        return bot.get_guild(gid)
    return bot.guilds[0] if bot.guilds else None
