"""/setup steps: channel topics and pinned channel guides.

Topics come from the layout spec (`ChannelSpec.topic`); Discord takes them only
when a channel is created, so a step sets them on existing channels too,
editing only a topic that differs (Discord allows about 2 channel edits per 10
minutes per channel). Game channels aren't in the spec: the Live cog owns
their topics.

Guides (vezina.layout.guides) are bot embeds, one per channel, pinned. The
message id is kept in kv (`guide:<channel>`, or a former name's key: /setup
renamed the channel); later runs edit it in place when the text changed, pin
it again if it was unpinned, and post a new one if it was deleted. With the id
lost, the bot's guide already pinned in the channel (under any title the
channel's guide has: betting on or off) is adopted rather than posted twice.
The "pinned a message" notice Discord adds is deleted as housekeeping.
A channel the bot can't post in is reported and skipped.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from vezina import names
from vezina.layout.guides import (
    COLOUR,
    MODERATORS,
    MODERATORS_NO_BETTING,
    THE_BOOKS,
    THE_BOOKS_NO_BETTING,
    THE_BOOKS_NO_PROPS,
    Guide,
    all_guides,
)
from vezina.layout.spec import build_spec
from vezina.posts import link_channels
from vezina.services.guild import live_text_channels
from vezina.services.quiet_deletes import mark
from vezina.services.refs import same_embed
from vezina.services.text import NO_PINGS

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
REASON = "Vezina /setup: channel guide"
FAILURES_SHOWN = 5  # failed channels named in the /setup reply; the rest are counted
PIN_NOTICE_SCAN = 10  # newest messages searched for the pin notice right after pinning


def kv_key(channel_name: str) -> str:
    return f"guide:{channel_name}"


def guide_titles(guide: Guide) -> set[str]:
    """Every title the guide of `guide`'s channel may have (its variants)."""
    variants = (*all_guides(), THE_BOOKS_NO_PROPS, THE_BOOKS_NO_BETTING, MODERATORS_NO_BETTING)
    return {g.title for g in variants if g.channel == guide.channel}


def configured_guide(guide: Guide, config: Any) -> Guide:
    """The variant of `guide` that only points at commands this config has."""
    if guide is THE_BOOKS and not config.parlays.enabled:
        return THE_BOOKS_NO_BETTING  # no betting commands to point at
    if guide is THE_BOOKS and not (config.odds.prop_markets and config.odds.api_key):
        return THE_BOOKS_NO_PROPS  # /props would say they aren't offered
    if guide is MODERATORS and not config.parlays.enabled:
        return MODERATORS_NO_BETTING  # no /bet-void or /bet-status
    return guide


def layout_channel(guild: Any, category: str, name: str) -> Any | None:
    """The text channel `name` in its spec category (never a parked namesake),
    or in it under a former name (names.FORMER_NAMES) the cache still shows
    right after /setup renamed it."""
    places = (category, *names.FORMER_NAMES.get(category, ()))
    for channel in guild.text_channels:
        if channel.name == name and getattr(channel.category, "name", None) in places:
            return channel
    return None


def failure_line(what: str, failed: list[str]) -> str:
    shown = ", ".join(failed[:FAILURES_SHOWN])
    more = f" and {len(failed) - FAILURES_SHOWN} more" if len(failed) > FAILURES_SHOWN else ""
    return f"⚠️ Couldn't {what} in {shown}{more}; see the bot log."


async def topics_step(bot: Any, guild: discord.Guild) -> str | None:
    """Give every spec text channel its topic, editing only those that differ."""
    changed = 0
    failed: list[str] = []
    for category in build_spec(bot.config).categories:
        for spec in category.channels:
            if spec.kind != "text" or not spec.topic:
                continue
            channel = layout_channel(guild, category.name, spec.name)
            if channel is None or (channel.topic or "") == spec.topic:
                continue
            try:
                await channel.edit(topic=spec.topic, reason="Vezina /setup: channel topic")
            except discord.HTTPException as exc:
                log.warning("topic of #%s not set: %s", spec.name, exc)
                failed.append(channel.mention)
                continue
            changed += 1
    lines = [f"Channel topics set: {changed}"] if changed else []
    if failed:
        lines.append(failure_line("set the topic", failed))
    return "\n".join(lines) or None


def guide_embed(guide: Guide, channel_id: Callable[[str], int | None]) -> discord.Embed:
    return discord.Embed(
        title=guide.title, description=link_channels(guide.body, channel_id), colour=COLOUR
    )


async def pin(bot: Any, channel: Any, message: Any) -> None:
    """Pin `message` and delete the "pinned a message" notice Discord posts."""
    await message.pin(reason=REASON)
    with contextlib.suppress(discord.HTTPException):
        # newest first: the notice was just posted, however busy the channel
        async for notice in channel.history(limit=PIN_NOTICE_SCAN):
            reference = notice.reference
            if (
                notice.type == discord.MessageType.pins_add
                and reference is not None
                and reference.message_id == message.id
            ):
                mark(bot, notice.id)  # housekeeping: #mod-log skips it
                await notice.delete()
                break


async def pinned_guide(bot: Any, channel: Any, guide: Guide) -> Any | None:
    """The bot's own guide of `guide`'s channel (any variant's title) already
    pinned in `channel`, or None (also when the pins can't be read)."""
    me = bot.user
    if me is None:
        return None
    titles = guide_titles(guide)
    try:
        async for message in channel.pins(limit=None):
            if message.author.id == me.id and message.embeds and message.embeds[0].title in titles:
                return message
    except discord.HTTPException as exc:
        log.warning("pins of #%s not read: %s", guide.channel, exc)
    return None


async def stored_guide(bot: Any, guide: Guide) -> tuple[str, dict]:
    """(kv key, stored {"channel", "message"}) of `guide`'s message: under its
    channel's key, else a former name's (/setup renamed the channel); ({} if none)."""
    for name in (guide.channel, *names.FORMER_NAMES.get(guide.channel, ())):
        stored = json.loads(await bot.db.kv_get(kv_key(name)) or "{}")
        if stored.get("message"):
            return kv_key(name), stored
    return kv_key(guide.channel), {}


async def sync_guide(bot: Any, channel: Any, guide: Guide, embed: discord.Embed) -> str | None:
    """Post, update or re-pin one guide. Returns what changed ("posted",
    "updated", "pinned") or None."""
    key = kv_key(guide.channel)
    found_key, stored = await stored_guide(bot, guide)
    message = None
    if stored.get("channel") == channel.id and stored.get("message"):
        with contextlib.suppress(discord.NotFound):
            message = await channel.fetch_message(stored["message"])
    if message is not None and found_key != key:  # the channel was renamed
        await bot.db.kv_set(key, json.dumps({"channel": channel.id, "message": message.id}))
        await bot.db.kv_delete(found_key)
    if message is None and (message := await pinned_guide(bot, channel, guide)) is not None:
        log.info("guide in #%s: adopted the pinned message %s", guide.channel, message.id)
        await bot.db.kv_set(key, json.dumps({"channel": channel.id, "message": message.id}))
    if message is None:
        message = await channel.send(embed=embed, allowed_mentions=NO_PINGS)
        # stored before pinning: a failed pin is retried next run, not reposted
        await bot.db.kv_set(key, json.dumps({"channel": channel.id, "message": message.id}))
        await pin(bot, channel, message)
        return "posted"
    outcome = None
    if not same_embed(message, embed):
        await message.edit(embed=embed)
        outcome = "updated"
    if not message.pinned:
        await pin(bot, channel, message)
        outcome = outcome or "pinned"
    return outcome


async def guides_step(bot: Any, guild: discord.Guild) -> str | None:
    """Post or update every channel guide that has its channel. A guide's
    {#name} links point at the live channel, never an archived namesake."""
    channel_ids = {c.name: c.id for c in live_text_channels(guild)}
    counts: Counter[str] = Counter()
    failed: list[str] = []
    for guide in (configured_guide(g, bot.config) for g in all_guides()):
        channel = layout_channel(guild, guide.category, guide.channel)
        if channel is None:
            continue
        try:
            outcome = await sync_guide(bot, channel, guide, guide_embed(guide, channel_ids.get))
        except discord.HTTPException as exc:
            log.warning("guide in #%s not posted: %s", guide.channel, exc)
            failed.append(channel.mention)
            continue
        if outcome:
            counts[outcome] += 1
    lines = []
    if counts:
        lines.append("Channel guides " + ", ".join(f"{k}: {n}" for k, n in sorted(counts.items())))
    if failed:
        lines.append(failure_line("post or pin the guide", failed))
    return "\n".join(lines) or None


class ChannelGuides(commands.Cog):
    # run by /setup after the layout, see cogs.setup.collect_steps
    setup_steps = ((70, topics_step), (71, guides_step))

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot


async def setup(bot: Vezina) -> None:
    await bot.add_cog(ChannelGuides(bot))
