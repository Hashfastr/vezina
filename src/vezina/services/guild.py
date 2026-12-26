"""The one guild the bot serves, and its live channels by name."""

from __future__ import annotations

from typing import Any

from vezina import names


def main_guild(bot: Any) -> Any:
    """The configured guild (bot.guild_id), else the first guild joined; None if none."""
    gid = bot.config.bot.guild_id
    if gid:
        return bot.get_guild(gid)
    return bot.guilds[0] if bot.guilds else None


def live_text_channels(guild: Any) -> list[Any]:
    """`guild`'s text channels outside Archive and Legacy. /archive (and /cutover)
    park a channel there under its old name and /setup makes a fresh one, so a
    lookup by name alone could pick the mods-only parked copy."""
    return [
        c
        for c in guild.text_channels
        if not names.is_parked_category(getattr(c.category, "name", None))
    ]


def live_text_channel(guild: Any, name: str) -> Any | None:
    """The text channel called `name`, never a parked namesake; None if missing."""
    return next((c for c in live_text_channels(guild) if c.name == name), None)


def approvals_channel(guild: Any) -> Any | None:
    """#mod-approvals (gender requests, team GIFs), never a parked namesake."""
    return live_text_channel(guild, names.MOD_APPROVALS)
