"""Turn a `FeedEntry` into a Discord embed. Pure: no I/O."""

from __future__ import annotations

from urllib.parse import urlparse

import discord

from vezina.feeds.fetch import FeedEntry, truncate
from vezina.nhl.teams import Team

TITLE_MAX = 256
DESCRIPTION_MAX = 4096
NEUTRAL_COLOUR = 0x5865F2


def _host(url: str) -> str:
    return urlparse(url).hostname or ""


def entry_embed(entry: FeedEntry, team: Team | None, feed_url: str = "") -> discord.Embed:
    """Embed for one feed entry, coloured by `team` and footed with the source host.

    The footer uses `feed_url`'s host when given, else the entry link's host.
    """
    title = truncate(entry.title or entry.link or "Untitled", TITLE_MAX)
    embed = discord.Embed(
        title=title,
        url=entry.link or None,
        description=truncate(entry.summary, DESCRIPTION_MAX) or None,
        colour=team.color if team else NEUTRAL_COLOUR,
        timestamp=entry.published,
    )
    if entry.image_url:
        embed.set_image(url=entry.image_url)
    if host := _host(feed_url or entry.link):
        embed.set_footer(text=host)
    return embed
