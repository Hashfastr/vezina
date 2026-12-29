"""Archive service: the bot never hard-deletes text channels, it archives them.

A channel being removed (a finished game's) is made moderator-only (every
moderator role, `permissions.moderator_roles`) and parked in the Archive
category. Voice channels carry no history, so they are simply deleted. Old
archived channels are pruned later, except those archived to keep (`keep`:
a retired layout channel, see layout.reconcile.ArchiveChannel).

The decision is a pure function (`decide`); `archive_channel` applies it.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import discord

from vezina import names
from vezina.db import Database, utcnow
from vezina.layout.materialize import PermissionOverwrites
from vezina.permissions import moderator_roles

log = logging.getLogger(__name__)

CATEGORY_LIMIT = 50  # Discord allows at most 50 channels per category

Kind = Literal["text", "voice"]

# Every guild channel except a category can be moved into one (discord.abc.GuildChannel
# itself declares no edit()). MediaChannel is a ForumChannel.
MovableChannel = (
    discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.ForumChannel
)
MOVABLE_CHANNELS = (
    discord.TextChannel,
    discord.VoiceChannel,
    discord.StageChannel,
    discord.ForumChannel,
)


@dataclass(frozen=True)
class ArchiveIt:
    """Make the channel moderator-only and move it to the Archive category."""


@dataclass(frozen=True)
class DeleteVoice:
    """Delete the (voice) channel outright."""


Decision = ArchiveIt | DeleteVoice


def decide(kind: Kind) -> Decision:
    """What removing a channel means: a voice channel is deleted (nothing
    worth keeping), any other is archived."""
    return DeleteVoice() if kind == "voice" else ArchiveIt()


def channel_kind(channel: discord.abc.GuildChannel) -> Kind:
    voice_types = (discord.ChannelType.voice, discord.ChannelType.stage_voice)
    return "voice" if channel.type in voice_types else "text"


def archive_overwrites(
    guild: discord.Guild, moderators: Sequence[discord.Role]
) -> PermissionOverwrites:
    """Only moderators (every one of `moderators`) and the bot itself, so it can
    prune later, may view."""
    overwrites: PermissionOverwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, manage_channels=True),
    }
    for moderator in moderators:
        overwrites[moderator] = discord.PermissionOverwrite(view_channel=True)
    return overwrites


async def ensure_archive_category(
    guild: discord.Guild, moderators: Sequence[discord.Role]
) -> discord.CategoryChannel:
    category = discord.utils.get(guild.categories, name=names.ARCHIVE)
    if category is None:
        category = await guild.create_category(
            names.ARCHIVE,
            overwrites=archive_overwrites(guild, moderators),
            reason="Vezina: archive category",
        )
    return category


async def archive_channel(
    guild: discord.Guild,
    channel: discord.abc.GuildChannel,
    db: Database,
    *,
    config: Any,
    reason: str,
    keep: bool = False,
) -> Decision:
    """Remove `channel` the safe way (see module docstring). Returns the decision applied.
    `keep`: never pruned (no archive row), like a channel archived by hand: a
    retired layout channel stays until a moderator deletes it."""
    decision = decide(channel_kind(channel))
    if isinstance(decision, DeleteVoice):
        await channel.delete(reason=reason)
        return decision
    if not isinstance(channel, MOVABLE_CHANNELS):
        raise TypeError(f"can't archive {channel.type} channel {channel.name}")

    moderators = moderator_roles(guild, config)
    if not moderators:
        log.warning("moderator role missing; archive visible to admins only")
    category = await ensure_archive_category(guild, moderators)
    # Archiving a channel already in the Archive category needs no room and keeps
    # its original archived_at, so archiving it again can't extend its retention.
    already = channel.category is not None and channel.category.name == names.ARCHIVE
    if not already and len(category.channels) >= CATEGORY_LIMIT:
        await adopt_untracked_games(category, db)
        # channels in Archive the prune can't touch (no row) take room too
        rows = await db.fetchall("SELECT channel_id FROM archived_channels")
        tracked = {r["channel_id"] for r in rows}
        untracked = sum(1 for c in category.channels if getattr(c, "id", None) not in tracked)
        await prune_archive(guild, db, retain_days=None, cap=max(0, CATEGORY_LIMIT - 1 - untracked))
    # Passing `overwrites` replaces all existing ones, dropping per-member grants.
    await channel.edit(
        category=category, overwrites=archive_overwrites(guild, moderators), reason=reason
    )
    if keep:
        await db.execute("DELETE FROM archived_channels WHERE channel_id = ?", (channel.id,))
        return decision
    keep_date = "archived_channels.archived_at" if already else "excluded.archived_at"
    await db.execute(
        "INSERT INTO archived_channels (channel_id, name, reason, archived_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT (channel_id) DO UPDATE SET "
        f"name = excluded.name, reason = excluded.reason, archived_at = {keep_date}",
        (channel.id, channel.name, reason, utcnow()),
    )
    return decision


def select_for_pruning(
    rows: Sequence[sqlite3.Row | Mapping[str, Any]],
    retain_days: int | None,
    cap: int,
    now: datetime,
) -> list[int]:
    """Channel ids to delete: older than `retain_days`, or beyond the newest `cap`.

    Rows need `channel_id` and `archived_at` (ISO-8601). `retain_days=None`
    disables the age rule.
    """
    newest_first = sorted(rows, key=lambda r: r["archived_at"], reverse=True)
    cutoff = None if retain_days is None else now - timedelta(days=retain_days)
    doomed = []
    for index, row in enumerate(newest_first):
        too_old = cutoff is not None and datetime.fromisoformat(row["archived_at"]) < cutoff
        if too_old or index >= cap:
            doomed.append(row["channel_id"])
    return doomed


async def adopt_untracked_games(category: discord.CategoryChannel, db: Database) -> int:
    """Track game channels sitting in Archive without an archive row (archived
    before the database was reset, or by another copy of the bot), so the
    retention prune can make room: a full Archive (Discord's 50) otherwise
    stops every game from being archived. Their archive date is when their
    last message was posted (a game channel is archived soon after its game),
    or the channel's creation for an empty one: the oldest go first, and one
    archived lately isn't deleted early by the retention prune. Only game
    channels: anything else a moderator put there is never deleted. Returns
    how many were adopted."""
    games = [c for c in category.channels if names.is_game_channel(getattr(c, "name", ""))]
    if not games:
        return 0
    rows = await db.fetchall("SELECT channel_id FROM archived_channels")
    tracked = {r["channel_id"] for r in rows}
    adopted = 0
    for channel in games:
        if channel.id in tracked:
            continue
        last = max(channel.id, getattr(channel, "last_message_id", None) or 0)
        archived_at = discord.utils.snowflake_time(last).isoformat()
        await db.execute(
            "INSERT OR IGNORE INTO archived_channels (channel_id, name, reason, archived_at) "
            "VALUES (?, ?, ?, ?)",
            (channel.id, channel.name, "adopted: untracked game channel in Archive", archived_at),
        )
        adopted += 1
    if adopted:
        log.info("adopted %d untracked game channels in Archive for retention", adopted)
    return adopted


async def prune_archive(
    guild: discord.Guild,
    db: Database,
    *,
    retain_days: int | None,
    cap: int = CATEGORY_LIMIT,
    now: datetime | None = None,
) -> list[int]:
    """Delete archived channels selected by `select_for_pruning`; returns their ids.

    A channel no longer in the Archive category was restored by a moderator:
    it is left alone and only its archive row is dropped.
    """
    rows = await db.fetchall("SELECT channel_id, archived_at FROM archived_channels")
    doomed = select_for_pruning(rows, retain_days, cap, now or datetime.now(UTC))
    for channel_id in doomed:
        channel = guild.get_channel(channel_id)
        if channel is not None and getattr(channel.category, "name", None) == names.ARCHIVE:
            try:
                await channel.delete(reason="Vezina: archive retention")
            except discord.NotFound:
                pass
            except discord.HTTPException:  # keep the row; retried next prune
                log.exception("deleting archived channel %s failed", channel_id)
                continue
        await db.execute("DELETE FROM archived_channels WHERE channel_id = ?", (channel_id,))
    return doomed
