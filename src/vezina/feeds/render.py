"""Turn a `FeedEntry` into a Discord embed. Pure: no I/O."""

from __future__ import annotations

import unicodedata
from urllib.parse import urlparse

import discord

from vezina.feeds.fetch import FeedEntry, truncate
from vezina.nhl.teams import Team
from vezina.services.text import EMBED_DESCRIPTION_MAX

TITLE_MAX = 256
NEUTRAL_COLOUR = 0x5865F2


def is_http(url: str | None) -> bool:
    """Only http(s) links go into embeds: Discord rejects others (javascript:,
    data:) with a 400, which would drop the entry."""
    return bool(url) and urlparse(url).scheme in ("http", "https")


def _host(url: str) -> str:
    return urlparse(url).hostname or ""


def entry_title(entry: FeedEntry) -> str:
    link = entry.link if is_http(entry.link) else None
    return truncate(entry.title or link or "Untitled", TITLE_MAX)


def entry_key(entry: FeedEntry) -> str:
    """What identifies an entry's post in a channel: its embed's URL, or its
    title when it has no usable link (see `embed_key`)."""
    return entry.link if is_http(entry.link) else entry_title(entry)


def embed_key(embed: discord.Embed) -> str | None:
    """`entry_key` of the entry a posted embed shows."""
    return embed.url or embed.title


_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'})


def title_key(title: str | None) -> str | None:
    """A headline compared loosely (case, curly quotes, spacing, trailing
    punctuation): two copies of one story under different ids and links, such
    as NHL.com's team and league recaps, share it. None for no headline."""
    text = unicodedata.normalize("NFKC", title or "").translate(_QUOTES).casefold()
    text = " ".join(text.split()).rstrip(" .!?…")
    return text or None


def entry_title_key(entry: FeedEntry) -> str | None:
    """`title_key` of the headline an entry's embed shows; None without one (an
    untitled entry's embed falls back to its link, which `entry_key` covers)."""
    return title_key(truncate(entry.title, TITLE_MAX)) if entry.title else None


def entry_embed(entry: FeedEntry, team: Team | None, feed_url: str = "") -> discord.Embed:
    """Embed for one feed entry, coloured by `team` and footed with the source host.

    The footer uses `feed_url`'s host when given, else the entry link's host.
    """
    link = entry.link if is_http(entry.link) else None
    title = entry_title(entry)
    # feeds are third-party text: no masked links ("[NHL statement](https://phish)")
    # or other markdown in the description
    summary = discord.utils.escape_markdown(entry.summary or "")
    embed = discord.Embed(
        title=title,
        url=link,
        description=truncate(summary, EMBED_DESCRIPTION_MAX) or None,
        colour=team.color if team else NEUTRAL_COLOUR,
        timestamp=entry.published,
    )
    if is_http(entry.image_url):
        embed.set_image(url=entry.image_url)
    if host := _host(feed_url or link or ""):
        embed.set_footer(text=host)
    return embed
