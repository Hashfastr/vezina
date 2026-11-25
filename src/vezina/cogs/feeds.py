"""Feeds cog: poll RSS/Atom feeds and post new entries into channels.

Team feeds post to that team's `<slug>-feed` channel; feeds without a team post
to #news-feed. Moderators manage subscriptions with `/feed add|remove|list`;
/setup subscribes every team's feed channel to its NHL.com news.
Fetching, dedupe and storage live in `vezina.feeds`; this module only does
Discord I/O.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import discord
import feedparser
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.cogs.team_actions import main_guild
from vezina.feeds.fetch import is_nhl_stories, nhl_news_url, parse_nhl_stories
from vezina.feeds.render import entry_embed
from vezina.feeds.safe_http import TooLarge, UnsafeURL, safe_get
from vezina.feeds.store import Feed, add_feed, list_feeds, poll_feed, remove_feed, set_channel
from vezina.nhl import teams
from vezina.nhl.teams import Team
from vezina.services.loops import survive
from vezina.services.text import join_lines

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)

USER_AGENT = "Vezina Discord bot"
HTTP_TIMEOUT = 15.0
MAX_POSTS_PER_FEED = 5  # per tick; older surplus entries are skipped (already marked seen)
MESSAGE_MAX = 2000


def target_channel_name(team: Team | None) -> str:
    """Channel a feed posts to: the team's feed channel, or #news-feed."""
    return names.team_channel(team, "feed") if team else names.NEWS_FEED


def resolve_team(abbrev: str | None) -> Team | None:
    """Team for an abbreviation, None when no abbreviation. Raises KeyError if unknown."""
    return teams.team(abbrev) if abbrev else None


def is_http_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


async def check_feed(http: httpx.AsyncClient, url: str) -> str | None:
    """Fetch `url` once; return an error message if it isn't a usable feed, else None."""
    try:
        resp = await safe_get(http, url)
    except (UnsafeURL, TooLarge) as exc:
        return f"Can't use that feed: {exc}."
    except httpx.HTTPStatusError as exc:
        return f"Could not fetch feed: HTTP {exc.response.status_code}."
    except (httpx.HTTPError, TimeoutError):
        return "Could not fetch feed: the site didn't answer."
    if is_nhl_stories(url):
        try:
            await asyncio.to_thread(parse_nhl_stories, resp.content)
        except ValueError:
            return "That URL does not look like an NHL.com stories feed."
        return None
    parsed = await asyncio.to_thread(feedparser.parse, resp.content)
    if not parsed.entries and not parsed.version:
        return "That URL does not look like an RSS or Atom feed."
    return None


async def subscribe_nhl_news(db: Any, channels: Iterable[Any]) -> tuple[int, list[str]]:
    """Subscribe each team's feed channel to its NHL.com news, skipping ones
    already subscribed. Returns (feeds added, teams with no feed channel)."""
    channels = list(channels)
    added, missing = 0, []
    for team in teams.TEAMS:
        channel = live_feed_channel(channels, team)
        if channel is None:
            missing.append(team.abbrev)
            continue
        try:
            await add_feed(db, nhl_news_url(team), channel.id, team.abbrev)
        except sqlite3.IntegrityError:
            continue  # already subscribed
        added += 1
    return added, missing


async def nhl_news_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step: every team's feed channel follows that team's NHL.com news."""
    added, missing = await subscribe_nhl_news(bot.db, guild.text_channels)
    text = f"NHL.com news feeds: {added} added."
    if missing:
        text += f" No feed channel for {', '.join(missing)}."
    return text


def live_feed_channel(channels: Iterable[Any], team: Team | None) -> Any:
    """The channel a feed for `team` should post to: named for it, not archived,
    preferring the one in the expected category (team's own or News)."""
    name = target_channel_name(team)
    category = names.team_category(team) if team else names.NEWS
    live = [
        c for c in channels if c.name == name and getattr(c.category, "name", None) != names.ARCHIVE
    ]
    return next((c for c in live if getattr(c.category, "name", None) == category), None) or (
        live[0] if live else None
    )


async def feed_channel(bot: Any, feed: Feed) -> Any:
    """The channel a feed posts to. If the stored one was archived (or deleted)
    and /setup made a new one under the same name, the feed moves to it rather
    than posting into the mods-only archived copy."""
    channel = bot.get_channel(feed.channel_id)
    if channel is not None and getattr(channel.category, "name", None) != names.ARCHIVE:
        return channel
    guild = main_guild(bot)
    current = guild and live_feed_channel(guild.text_channels, resolve_team(feed.team))
    if current is None:
        return None
    if not await set_channel(bot.db, feed.id, current.id):
        log.info("feed %s removed: #%s already has that feed", feed.id, current.name)
        return None
    log.info("feed %s moved from archived/missing channel to #%s", feed.id, current.name)
    return current


async def post_feed(bot: Any, http: httpx.AsyncClient, feed: Feed) -> int:
    """Poll one feed and post its new entries oldest first. Returns posts sent.

    Feeds whose channel no longer exists are skipped without fetching.
    httpx and Discord errors propagate; the loop logs them per feed.
    """
    channel = await feed_channel(bot, feed)
    if channel is None:
        log.warning("feed %s: channel %s is gone, skipping", feed.id, feed.channel_id)
        return 0
    entries = (await poll_feed(bot.db, http, feed))[-MAX_POSTS_PER_FEED:]
    team = resolve_team(feed.team)
    for entry in entries:
        await channel.send(embed=entry_embed(entry, team, feed.url))
    return len(entries)


def feed_line(feed: Feed) -> str:
    team = f" [{feed.team}]" if feed.team else ""
    return f"`{feed.id}` <#{feed.channel_id}>{team} {feed.url}"


class Feeds(commands.Cog):
    setup_steps = ((45, nhl_news_step),)  # run by /setup, see cogs.setup.collect_steps
    group = app_commands.Group(
        name="feed",
        description="Manage RSS/X feeds",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.http: httpx.AsyncClient | None = None

    async def cog_load(self) -> None:
        self.http = httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=HTTP_TIMEOUT)
        self.poll_loop.change_interval(minutes=self.bot.config.feeds.poll_minutes)
        self.poll_loop.start()

    @property
    def client(self) -> httpx.AsyncClient:
        """The HTTP client opened by cog_load."""
        if self.http is None:
            raise RuntimeError("Feeds cog is not loaded")
        return self.http

    async def cog_unload(self) -> None:
        self.poll_loop.cancel()
        if self.http is not None:
            await self.http.aclose()

    @tasks.loop(minutes=10)
    @survive
    async def poll_loop(self) -> None:
        await self.poll_all()

    async def poll_all(self) -> tuple[int, int]:
        """Poll every feed once; returns (feeds polled, feeds that failed)."""
        http = self.client
        feeds = await list_feeds(self.bot.db)
        failed = 0
        for feed in feeds:
            try:
                await post_feed(self.bot, http, feed)
            except (httpx.HTTPError, discord.HTTPException) as exc:
                failed += 1
                log.warning("feed %s (%s) failed: %s", feed.id, feed.url, exc)
            except Exception:  # one broken feed must not stop the others
                failed += 1
                log.exception("feed %s (%s) failed", feed.id, feed.url)
        return len(feeds), failed

    @poll_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    @group.command(name="add", description="Subscribe a channel to an RSS/Atom feed")
    @app_commands.describe(url="Feed URL (http/https)", team="Team abbreviation, e.g. TOR")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def add(
        self, interaction: discord.Interaction, url: str, team: str | None = None
    ) -> None:
        guild = interaction.guild
        if guild is None:  # guild_only
            return
        await interaction.response.defer(ephemeral=True)
        text = await self.add_feed(guild, url, team)
        await interaction.followup.send(text, ephemeral=True)

    async def add_feed(self, guild: discord.Guild, url: str, abbrev: str | None) -> str:
        """Validate and store a subscription; returns the reply for the moderator."""
        if not is_http_url(url):
            return "Feed URL must start with http:// or https://."
        try:
            team = resolve_team(abbrev)
        except KeyError:
            return f"Unknown team `{abbrev}`."
        channel = live_feed_channel(guild.text_channels, team)
        if channel is None:
            return f"No #{target_channel_name(team)} channel found."
        if error := await check_feed(self.client, url):
            return error
        try:
            feed_id = await add_feed(self.bot.db, url, channel.id, team.abbrev if team else None)
        except sqlite3.IntegrityError:
            return f"{channel.mention} is already subscribed to that feed."
        return f"Feed `{feed_id}` added: {url} → {channel.mention}."

    @group.command(name="remove", description="Remove a feed subscription")
    @app_commands.describe(feed_id="Feed id from /feed list")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def remove(self, interaction: discord.Interaction, feed_id: int) -> None:
        removed = await remove_feed(self.bot.db, feed_id)
        text = f"Feed `{feed_id}` removed." if removed else f"No feed with id `{feed_id}`."
        await interaction.response.send_message(text, ephemeral=True)

    @group.command(name="list", description="List feed subscriptions")
    @app_commands.describe(team="Only this team's feeds")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def list_cmd(self, interaction: discord.Interaction, team: str | None = None) -> None:
        await interaction.response.send_message(await self.list_text(team), ephemeral=True)

    async def list_text(self, abbrev: str | None) -> str:
        """Feed listing, optionally filtered to one team."""
        try:
            team = resolve_team(abbrev)
        except KeyError:
            return f"Unknown team `{abbrev}`."
        feeds = await list_feeds(self.bot.db)
        if team:
            feeds = [f for f in feeds if f.team == team.abbrev]
        if not feeds:
            return "No feeds."
        return join_lines([feed_line(f) for f in feeds])


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Feeds(bot))
