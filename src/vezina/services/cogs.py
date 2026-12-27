"""Reaching another cog: by its name, never by its class.

discord.py's load_extension runs a cog's module anew even when it was imported
already, so a cog class imported from a cog module at run time can be an older
copy than the loaded cog's class, and isinstance against it is False. Look a
cog up with `loaded_cog` and type the result with its class imported under
TYPE_CHECKING only:

    if TYPE_CHECKING:
        from vezina.cogs.swearjar import SwearJar

    jar: SwearJar | None = loaded_cog(bot, SWEAR_JAR_COG)
"""

from __future__ import annotations

from typing import Any


def loaded_cog(bot: Any, name: str) -> Any:
    """The cog loaded under `name`, or None (not loaded, or `bot` is a stand-in
    without cogs)."""
    get_cog = getattr(bot, "get_cog", None)
    return get_cog(name) if callable(get_cog) else None
