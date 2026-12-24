"""Archive service: the bot never hard-deletes text channels, it archives them.

A channel being removed either moves back to its home category, or is made
moderator-only (every moderator role, `permissions.moderator_roles`) and
parked in the Archive category. Voice channels carry no
history, so they are simply deleted. Old archived channels are pruned later.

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
from vezina.layout.materialize import PermissionOverwrites, bot_flags, guild_roles, materialize
from vezina.layout.spec import (
    ServerSpec,
    channel_overwrites,
    home_category,
    settable_overwrites,
)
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
class Relocate:
    """Move the channel to its home category instead of archiving it."""

    category: str


@dataclass(frozen=True)
class ArchiveIt:
    """Make the channel moderator-only and move it to the Archive category."""


@dataclass(frozen=True)
class DeleteVoice:
    """Delete the (voice) channel outright."""


Decision = Relocate | ArchiveIt | DeleteVoice


def decide(
    kind: Kind,
    home_category: str | None,
    current_category: str | None,
    *,
    home_taken: bool = False,
) -> Decision:
    """Decide what removing a channel means.

    - voice channels are deleted (nothing worth keeping);
    - a live channel with a home category elsewhere goes home, unless its home
      already holds a channel of that name (`home_taken`);
    - otherwise (no home, already at home, or parked in Archive/Legacy: the old
      server's channels and archived ones must never be published) it is archived.
    """
    if kind == "voice":
        return DeleteVoice()
    if (
        home_category is not None
        and home_category != current_category
        and not names.is_parked_category(current_category)
        and not home_taken
    ):
        return Relocate(home_category)
    return ArchiveIt()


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
    spec: ServerSpec | None = None,
    reason: str,
) -> Decision:
    """Remove `channel` the safe way (see module docstring). Returns the decision applied.

    With `spec`, a live spec channel outside its home category goes home and gets
    the spec's role overwrites for it (not the category's: #rules, #welcome,
    #freaky-memes... differ from theirs). Member overwrites are kept. One in
    Archive/Legacy, or whose home already has a channel of its name, is archived.
    """
    current = channel.category.name if channel.category else None
    home = home_category(spec, channel.name) if spec is not None else None
    home_cat = discord.utils.get(guild.categories, name=home) if home is not None else None
    taken = home_cat is not None and any(
        c.name == channel.name and c.id != channel.id for c in home_cat.channels
    )
    decision = decide(channel_kind(channel), home, current, home_taken=taken)

    if isinstance(decision, DeleteVoice):
        await channel.delete(reason=reason)
        return decision
    if not isinstance(channel, MOVABLE_CHANNELS):
        raise TypeError(f"can't archive {channel.type} channel {channel.name}")
    if isinstance(decision, Relocate):
        target = discord.utils.get(guild.categories, name=decision.category)
        if target is not None and spec is not None:  # a home comes only from the spec
            await channel.edit(
                category=target,
                overwrites=_spec_overwrites(guild, channel, spec, config),
                reason=reason,
            )
            return decision
        log.warning("home category %r missing; archiving %s", decision.category, channel.name)
        decision = ArchiveIt()

    moderators = moderator_roles(guild, config)
    if not moderators:
        log.warning("moderator role missing; archive visible to admins only")
    category = await ensure_archive_category(guild, moderators)
    # Archiving a channel already in the Archive category needs no room and keeps
    # its original archived_at, so re-running /archive can't extend its retention.
    already = current == names.ARCHIVE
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
    keep_date = "archived_channels.archived_at" if already else "excluded.archived_at"
    await db.execute(
        "INSERT INTO archived_channels (channel_id, name, reason, archived_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT (channel_id) DO UPDATE SET "
        f"name = excluded.name, reason = excluded.reason, archived_at = {keep_date}",
        (channel.id, channel.name, reason, utcnow()),
    )
    return decision


def _spec_overwrites(
    guild: discord.Guild, channel: discord.abc.GuildChannel, spec: ServerSpec, config: Any
) -> PermissionOverwrites:
    """The spec's role overwrites for `channel`, plus its current member overwrites
    (team-mod grants, mutes), as /setup's SyncOverwrites does. Flags the bot
    doesn't hold server-wide (Use External Apps) are left out, as /setup leaves
    them out: Discord refuses the whole edit (403) otherwise."""
    mapping, missing = settable_overwrites(
        channel_overwrites(spec, channel.name) or {}, bot_flags(guild)
    )
    if missing:
        log.warning("bot lacks %s: left out of #%s's overwrites", sorted(missing), channel.name)
    members = {t: o for t, o in channel.overwrites.items() if not isinstance(t, discord.Role)}
    roles = materialize(mapping, guild_roles(guild, config), guild.self_role)
    return {**members, **roles}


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
