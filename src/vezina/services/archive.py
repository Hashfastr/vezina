"""Archive service: the bot never hard-deletes text channels, it archives them.

A channel being removed either moves back to its home category, or is made
moderator-only and parked in the Archive category. Voice channels carry no
history, so they are simply deleted. Old archived channels are pruned later.

The decision is a pure function (`decide`); `archive_channel` applies it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import discord

from vezina import names
from vezina.db import Database, utcnow

log = logging.getLogger(__name__)

CATEGORY_LIMIT = 50  # Discord allows at most 50 channels per category

Kind = Literal["text", "voice"]
HomeLookup = str | None | Callable[[str], str | None]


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
    channel_name: str, kind: Kind, home_category: str | None, current_category: str | None
) -> Decision:
    """Decide what removing a channel means.

    - voice channels are deleted (nothing worth keeping);
    - a channel with a home category elsewhere goes home;
    - otherwise (no home, or already at home) it is archived.
    """
    if kind == "voice":
        return DeleteVoice()
    if home_category is not None and home_category != current_category:
        return Relocate(home_category)
    return ArchiveIt()


def channel_kind(channel: discord.abc.GuildChannel) -> Kind:
    voice_types = (discord.ChannelType.voice, discord.ChannelType.stage_voice)
    return "voice" if channel.type in voice_types else "text"


def _resolve_home(home_category: HomeLookup, channel_name: str) -> str | None:
    return home_category(channel_name) if callable(home_category) else home_category


def archive_overwrites(
    guild: discord.Guild, moderator: discord.Role | None
) -> dict[discord.abc.Snowflake, discord.PermissionOverwrite]:
    """Only moderators (and the bot itself, so it can prune later) may view."""
    overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, manage_channels=True),
    }
    if moderator is not None:
        overwrites[moderator] = discord.PermissionOverwrite(view_channel=True)
    return overwrites


async def ensure_archive_category(
    guild: discord.Guild, moderator: discord.Role | None
) -> discord.CategoryChannel:
    category = discord.utils.get(guild.categories, name=names.ARCHIVE)
    if category is None:
        category = await guild.create_category(
            names.ARCHIVE,
            overwrites=archive_overwrites(guild, moderator),
            reason="Vezina: archive category",
        )
    return category


async def archive_channel(
    guild: discord.Guild,
    channel: discord.abc.GuildChannel,
    db: Database,
    *,
    moderator_role_name: str,
    home_category: HomeLookup = None,
    reason: str,
) -> Decision:
    """Remove `channel` the safe way (see module docstring). Returns the decision applied.

    `home_category` is the channel's home category name, or a lookup
    `name -> category name | None`.
    """
    current = channel.category.name if channel.category else None
    home = _resolve_home(home_category, channel.name)
    decision = decide(channel.name, channel_kind(channel), home, current)

    if isinstance(decision, DeleteVoice):
        await channel.delete(reason=reason)
        return decision
    if isinstance(decision, Relocate):
        target = discord.utils.get(guild.categories, name=decision.category)
        if target is not None:
            await channel.edit(category=target, sync_permissions=True, reason=reason)
            return decision
        log.warning("home category %r missing; archiving %s", decision.category, channel.name)
        decision = ArchiveIt()

    moderator = discord.utils.get(guild.roles, name=moderator_role_name)
    if moderator is None:
        log.warning(
            "moderator role %r missing; archive visible to admins only", moderator_role_name
        )
    category = await ensure_archive_category(guild, moderator)
    if len(category.channels) >= CATEGORY_LIMIT:
        await prune_archive(guild, db, retain_days=None, cap=CATEGORY_LIMIT - 1)
    # Passing `overwrites` replaces all existing ones, dropping per-member grants.
    await channel.edit(
        category=category, overwrites=archive_overwrites(guild, moderator), reason=reason
    )
    await db.execute(
        "INSERT OR REPLACE INTO archived_channels (channel_id, name, reason, archived_at) "
        "VALUES (?, ?, ?, ?)",
        (channel.id, channel.name, reason, utcnow()),
    )
    return decision


def select_for_pruning(
    rows: Sequence[Mapping], retain_days: int | None, cap: int, now: datetime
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
