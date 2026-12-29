"""Feeds cog: poll RSS/Atom feeds and post new entries into channels.

Team feeds post to that team's `<slug>-feed` channel; feeds without a team post
to #news. Moderators manage subscriptions with `/feed add|remove|list`;
/setup subscribes every team's feed channel to its NHL.com news.
`/feed backfill` (or `/refresh backfill_days:`) posts the last few days of
entries a channel is missing; polling and backfills take turns (one lock).
A #news post that mentions team roles (vezina.feeds.mentions) is forwarded
(Discord's message forward) to each of those teams' feed channels once: new
posts only (an edit isn't forwarded again), never the bot's own (its feed
posts, its webhooks'), a member's only once moderation leaves it up. The
forwards are recorded (`news_feed_forwards`) and deleted with the post, for
posts up to FORWARDS_KEPT_DAYS old.
Fetching, dedupe and storage live in `vezina.feeds`; this module does the
Discord I/O, plus the small /feed helpers (labels, choices, target channel).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from vezina import names
from vezina.feeds.fetch import FeedEntry, fetch_since, is_nhl_stories, nhl_news_url, parse_content
from vezina.feeds.mentions import is_news_channel, mentioned_teams
from vezina.feeds.render import embed_key, entry_embed, entry_key, entry_title_key, title_key
from vezina.feeds.safe_http import USER_AGENT, TooLarge, UnsafeURL, reuse_connections, safe_get
from vezina.feeds.store import (
    Feed,
    add_feed,
    add_forward,
    list_feeds,
    mark_seen,
    poll_feed,
    prune_forwards,
    recent_titles,
    record_title,
    remove_feed,
    set_channel,
    take_forwards,
)
from vezina.nhl import teams
from vezina.nhl.teams import Team, find_team
from vezina.permissions import MODERATOR, moderator_only
from vezina.services.choices import CHOICE_NAME_MAX, MAX_CHOICES, team_autocomplete
from vezina.services.guild import main_guild
from vezina.services.loops import survive
from vezina.services.quiet_deletes import mark as mark_quiet
from vezina.services.quiet_deletes import unmark as unmark_quiet
from vezina.services.replies import reply_late
from vezina.services.text import clip, join_lines

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)

HTTP_TIMEOUT = 15.0
FORWARDS_KEPT_DAYS = 30  # a deleted #news post this old keeps its forwards (pruned)
MAX_POSTS_PER_FEED = 5  # per tick; older surplus entries are skipped (already marked seen)
BACKFILL_DEFAULT_DAYS, BACKFILL_MAX_DAYS = 3, 7
BACKFILL_MAX_PER_FEED = 50  # newest kept when a feed has more in the window


def target_channel_name(team: Team | None) -> str:
    """Channel a feed posts to: the team's feed channel, or #news."""
    return names.team_channel(team, "feed") if team else names.NEWS


def resolve_team(text: str | None) -> Team | None:
    """The team `text` names (see find_team), None when there is no text.
    Raises KeyError if it names no team."""
    if not text:
        return None
    if (team := find_team(text)) is None:
        raise KeyError(text)
    return team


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
    try:
        await asyncio.to_thread(parse_content, url, resp.content, strict=True)
    except ValueError:
        kind = "an NHL.com stories" if is_nhl_stories(url) else "an RSS or Atom"
        return f"That URL does not look like {kind} feed."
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
    """/setup step: every team's feed channel follows that team's NHL.com news.
    Says nothing (None) when every team already does."""
    added, missing = await subscribe_nhl_news(bot.db, guild.text_channels)
    if not added and not missing:
        return None
    text = f"NHL.com news feeds: {added} added."
    if missing:
        text += f" No feed channel for {', '.join(missing)}."
    return text


def live_feed_channel(channels: Iterable[Any], team: Team | None) -> Any:
    """The channel a feed for `team` should post to: named for it (or a former
    name /setup hasn't renamed yet), not archived, preferring the one in the
    expected category (team's own or Information)."""
    name = target_channel_name(team)
    known = (name, *names.FORMER_NAMES.get(name, ()))
    category = names.team_category(team) if team else names.INFORMATION
    live = [
        c
        for c in channels
        if c.name in known and not names.is_parked_category(getattr(c.category, "name", None))
    ]
    live.sort(key=lambda c: known.index(c.name))  # its current name first
    return next((c for c in live if getattr(c.category, "name", None) == category), None) or (
        live[0] if live else None
    )


def feed_team(feed: Feed) -> tuple[bool, Team | None]:
    """(usable, team) for a stored feed. Not usable (logged) when its stored
    abbreviation no longer names a team (retired or relocated): the feed is
    skipped instead of failing every poll."""
    try:
        return True, resolve_team(feed.team)
    except KeyError:
        log.warning("feed %s: team %r no longer exists, skipping", feed.id, feed.team)
        return False, None


async def feed_channel(bot: Any, feed: Feed, team: Team | None) -> Any:
    """The channel a feed (of `team`) posts to. If the stored one was archived
    (or deleted) and /setup made a new one under the same name, the feed moves
    to it rather than posting into the mods-only archived copy."""
    channel = bot.get_channel(feed.channel_id)
    if channel is not None and not names.is_parked_category(
        getattr(channel.category, "name", None)
    ):
        return channel
    guild = main_guild(bot)
    current = guild and live_feed_channel(guild.text_channels, team)
    if current is None:
        return None
    if not await set_channel(bot.db, feed.id, current.id):
        log.info("feed %s removed: #%s already has that feed", feed.id, current.name)
        return None
    log.info("feed %s moved from archived/missing channel to #%s", feed.id, current.name)
    return current


async def post_feed(bot: Any, http: httpx.AsyncClient, feed: Feed) -> int:
    """Poll one feed and post its new entries oldest first. Returns posts sent.

    Feeds whose channel or team no longer exists are skipped without fetching.
    httpx errors propagate; the loop logs them per feed. An entry Discord
    refuses (an over-long link, a 5xx) is logged and skipped, not retried:
    polling marked it seen, so a restart can't post it (or the others) twice.
    """
    usable, team = feed_team(feed)
    if not usable:
        return 0
    channel = await feed_channel(bot, feed, team)
    if channel is None:
        log.warning("feed %s: channel %s is gone, skipping", feed.id, feed.channel_id)
        return 0
    entries = (await poll_feed(bot.db, http, feed))[-MAX_POSTS_PER_FEED:]
    shown = await recent_titles(bot.db, channel.id, datetime.now(UTC))
    sent = 0
    for entry in entries:
        try:
            if await post_entry(bot, channel, entry, team, feed.url, shown):
                sent += 1
        except discord.HTTPException as exc:
            log.warning("feed %s: entry %s not posted: %s", feed.id, entry.id, exc)
    return sent


async def post_entry(
    bot: Any, channel: Any, entry: FeedEntry, team: Team | None, feed_url: str, shown: set[str]
) -> bool:
    """Post `entry` unless `channel` showed its headline lately (`shown`: title
    keys, updated here). NHL.com publishes most recaps twice, on the team's site
    and league-wide, under different ids and links. False if skipped."""
    key = entry_title_key(entry)
    if key is not None and key in shown:
        log.info("feed entry %s not posted: #%s already showed %r", entry.id, channel, entry.title)
        return False
    await channel.send(embed=entry_embed(entry, team, feed_url))
    if key is not None:
        shown.add(key)
        await record_title(bot.db, channel.id, key, datetime.now(UTC))
    return True


TITLE_PREFIX = "title:"  # posted_keys' headline keys, apart from its link keys


async def posted_keys(channel: Any, author_id: int, since: datetime) -> set[str]:
    """`embed_key`s of the bot's posts in `channel` since `since`, plus their
    headlines' `title_key`s prefixed with TITLE_PREFIX."""
    keys: set[str] = set()
    async for message in channel.history(limit=None, after=since):
        if message.author.id == author_id:
            for embed in message.embeds:
                if key := embed_key(embed):
                    keys.add(key)
                if key := title_key(embed.title):
                    keys.add(TITLE_PREFIX + key)
    return keys


async def backfill_feed(
    bot: Any, http: httpx.AsyncClient, feed: Feed, since: datetime, posted: dict[int, set[str]]
) -> int:
    """Post the entries of `feed` since `since` its channel doesn't show yet,
    oldest first (at most BACKFILL_MAX_PER_FEED), and mark them all seen so
    polling won't post them again. `posted` caches each channel's keys across
    feeds. Every entry read (also those older than `since`) is marked seen: a
    feed backfilled before its first poll would otherwise post them then.
    Returns posts sent; httpx and Discord errors propagate."""
    usable, team = feed_team(feed)
    if not usable:
        return 0
    channel = await feed_channel(bot, feed, team)
    if channel is None:
        return 0
    window = await fetch_since(http, feed.url, since)
    entries = window.in_window
    if channel.id not in posted:
        keys = await posted_keys(channel, bot.user.id, since)
        recent = await recent_titles(bot.db, channel.id, datetime.now(UTC))
        posted[channel.id] = keys | {TITLE_PREFIX + k for k in recent}
    shown = posted[channel.id]
    todo = [e for e in reversed(entries) if entry_key(e) not in shown][-BACKFILL_MAX_PER_FEED:]
    titles = {k.removeprefix(TITLE_PREFIX) for k in shown if k.startswith(TITLE_PREFIX)}
    sent = 0
    try:
        for entry in todo:
            if await post_entry(bot, channel, entry, team, feed.url, titles):
                sent += 1
                shown.add(entry_key(entry))
            if key := entry_title_key(entry):
                shown.add(TITLE_PREFIX + key)
    finally:
        await mark_seen(bot.db, feed.id, window.all_entries)
    return sent


def feed_label(feed: Feed) -> str:
    """'12 · Toronto Maple Leafs · NHL.com news' (an autocomplete choice name)."""
    team = teams.BY_ABBREV.get(feed.team or "")
    who = team.name if team else "News feed"
    parsed = urlparse(feed.url)
    source = "NHL.com news" if is_nhl_stories(feed.url) else f"{parsed.hostname}{parsed.path}"
    label = f"{feed.id} · {who} · {source}"
    return clip(label, CHOICE_NAME_MAX)


def feed_choices(feeds: Iterable[Feed], text: str) -> list[tuple[str, int]]:
    """(label, feed id) for feeds whose label, team or URL contain every word typed."""
    words = text.lower().split()
    hits = []
    for feed in feeds:
        hay = f"{feed_label(feed)} {feed.team or ''} {feed.url}".lower()
        if all(w in hay for w in words):
            hits.append((feed_label(feed), feed.id))
    return hits[:MAX_CHOICES]


def feed_line(feed: Feed) -> str:
    team = f" [{feed.team}]" if feed.team else ""
    return f"`{feed.id}` <#{feed.channel_id}>{team} {feed.url}"


FORWARDED_TYPES = (discord.MessageType.default, discord.MessageType.reply)


class Feeds(commands.Cog):
    setup_steps = ((45, nhl_news_step),)  # run by /setup, see cogs.setup.collect_steps
    group = app_commands.Group(
        name="feed",
        description="Manage RSS/X feeds",
        guild_only=True,
        default_permissions=MODERATOR,
    )

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.http: httpx.AsyncClient | None = None
        self.lock = asyncio.Lock()  # a poll and a backfill must not both post an entry
        self.own_webhooks: dict[int, bool] = {}  # webhook id -> the bot's own (own_webhook)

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
        cutoff = datetime.now(UTC) - timedelta(days=FORWARDS_KEPT_DAYS)
        await prune_forwards(self.bot.db, discord.utils.time_snowflake(cutoff))

    async def poll_all(self) -> tuple[int, int]:
        """Poll every feed once; returns (feeds polled, feeds that failed)."""
        http = self.client
        async with self.lock, reuse_connections():
            feeds = await list_feeds(self.bot.db)
            failed = 0
            for feed in feeds:
                if await self._each(feed, post_feed(self.bot, http, feed)) is None:
                    failed += 1
        return len(feeds), failed

    async def backfill(self, days: int, abbrev: str | None = None) -> tuple[int, int, int]:
        """Post the last `days` days of entries each feed's channel is missing
        (only `abbrev`'s feeds if given). Returns (posts, feeds, feeds failed)."""
        http = self.client
        since = datetime.now(UTC) - timedelta(days=days)
        posted: dict[int, set[str]] = {}
        sent = failed = 0
        async with self.lock, reuse_connections():
            feeds = [f for f in await list_feeds(self.bot.db) if not abbrev or f.team == abbrev]
            for feed in feeds:
                count = await self._each(feed, backfill_feed(self.bot, http, feed, since, posted))
                if count is None:
                    failed += 1
                else:
                    sent += count
        return sent, len(feeds), failed

    @staticmethod
    async def _each(feed: Feed, work: Awaitable[int]) -> int | None:
        """Run one feed's work; None (logged) if it failed: one broken feed
        must not stop the others."""
        try:
            return await work
        except (httpx.HTTPError, discord.HTTPException, TimeoutError) as exc:
            # TimeoutError: safe_get's deadline (a slow site, not a bug to trace)
            log.warning(
                "feed %s (%s) failed: %s", feed.id, feed.url, str(exc) or type(exc).__name__
            )
        except Exception:
            log.exception("feed %s (%s) failed", feed.id, feed.url)
        return None

    @poll_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_clean_message(self, message: discord.Message, flagged: bool = False) -> None:
        """A member's post moderation left up (in the read-only #news: a moderator's)."""
        await self.forward_team_mentions(message)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Posts moderation never hands on: webhooks' (a followed announcement
        channel) and other bots', forwarded only with a team role of this
        server mentioned."""
        if message.author.bot:
            await self.forward_team_mentions(message)

    async def forward_team_mentions(self, message: discord.Message) -> int:
        """Forward a #news post to the feed channel of each team it mentions,
        once each. Returns forwards sent; a failed one is logged and skipped."""
        guild = message.guild
        if guild is None or not is_news_channel(message.channel):
            return 0
        me = self.bot.user
        if (me is not None and message.author.id == me.id) or message.type not in FORWARDED_TYPES:
            return 0
        found = mentioned_teams(r.name for r in message.role_mentions)
        if not found or (message.webhook_id is not None and await self.own_webhook(message)):
            return 0
        sent = 0
        for team in found:
            channel = live_feed_channel(guild.text_channels, team)
            if channel is None:
                log.warning("#news post %s not forwarded: no #%s", message.id, team.slug)
                continue
            try:
                forward = await message.forward(channel)
            except discord.HTTPException as exc:
                log.warning("#news post %s not forwarded to #%s: %s", message.id, channel.name, exc)
                continue
            await add_forward(self.bot.db, forward.id, message.id, channel.id)
            sent += 1
        return sent

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self.delete_forwards([payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self.delete_forwards(payload.message_ids)

    async def delete_forwards(self, message_ids: Iterable[int]) -> int:
        """Delete the forwards of these deleted #news posts (housekeeping:
        #mod-log skips them); returns how many were deleted."""
        deleted = 0
        for message_id, channel_id in await take_forwards(self.bot.db, message_ids):
            channel = self.bot.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue
            mark_quiet(self.bot, message_id)
            try:
                await channel.get_partial_message(message_id).delete()
            except discord.HTTPException as exc:
                unmark_quiet(self.bot, message_id)  # a later delete (a moderator's) shows
                if not isinstance(exc, discord.NotFound):
                    log.warning("forward %s in #%s not deleted: %s", message_id, channel.name, exc)
                continue
            deleted += 1
        return deleted

    async def own_webhook(self, message: discord.Message) -> bool:
        """Whether `message` came through one of the bot's own webhooks (the bot's
        own post: never forwarded; the link fixer only replies in #news).
        Owners are cached per webhook; unreadable ones count as not the bot's."""
        webhook_id = message.webhook_id
        if webhook_id is None:
            return False
        if webhook_id not in self.own_webhooks:
            channel: Any = message.channel
            try:
                hooks = await channel.webhooks()
            except discord.HTTPException as exc:
                log.warning("can't read #%s's webhooks: %s", channel, exc)
                return False
            me = self.bot.user
            for hook in hooks:
                self.own_webhooks[hook.id] = (
                    me is not None and hook.user is not None and hook.user.id == me.id
                )
            self.own_webhooks.setdefault(webhook_id, False)
        return self.own_webhooks[webhook_id]

    @group.command(name="add", description="Subscribe a channel to an RSS/Atom feed")
    @app_commands.autocomplete(team=team_autocomplete)
    @app_commands.describe(url="Feed URL (http/https)", team="Team abbreviation, e.g. TOR")
    @moderator_only()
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

    @group.command(name="backfill", description="Post the last few days of feed entries")
    @app_commands.autocomplete(team=team_autocomplete)
    @app_commands.describe(
        days=f"How many days back (default {BACKFILL_DEFAULT_DAYS})",
        team="Only this team's feeds, e.g. TOR",
    )
    @moderator_only()
    async def backfill_cmd(
        self,
        interaction: discord.Interaction,
        days: app_commands.Range[int, 1, BACKFILL_MAX_DAYS] = BACKFILL_DEFAULT_DAYS,
        team: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await reply_late(interaction, await self.backfill_text(days, team))

    async def backfill_text(self, days: int, abbrev: str | None) -> str:
        """Run a backfill; the reply for the moderator."""
        try:
            team = resolve_team(abbrev)
        except KeyError:
            return f"Unknown team `{abbrev}`."
        sent, feeds, failed = await self.backfill(days, team.abbrev if team else None)
        note = f", {failed} failed (see logs)" if failed else ""
        return f"Backfilled {days}d: {sent} posts from {feeds} feeds{note}."

    @group.command(name="remove", description="Remove a feed subscription")
    @app_commands.describe(feed_id="Feed to remove (type a team or site to search)")
    @moderator_only()
    async def remove(self, interaction: discord.Interaction, feed_id: int) -> None:
        removed = await remove_feed(self.bot.db, feed_id)
        text = f"Feed `{feed_id}` removed." if removed else f"No feed with id `{feed_id}`."
        await interaction.response.send_message(text, ephemeral=True)

    @remove.autocomplete("feed_id")
    async def remove_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        found = feed_choices(await list_feeds(self.bot.db), current)
        return [app_commands.Choice(name=label, value=fid) for label, fid in found]

    @group.command(name="list", description="List feed subscriptions")
    @app_commands.autocomplete(team=team_autocomplete)
    @app_commands.describe(team="Only this team's feeds")
    @moderator_only()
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
