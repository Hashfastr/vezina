"""/post: publish an editable markdown document (vezina.posts) to its channel.

Edit content/announcement.md (or rules.md), deploy, run `/post announcement`:
the messages already posted are edited in place, extra ones sent, surplus
ones deleted, so links to the announcement keep working. If one of the posted
messages was deleted by hand, the document is posted afresh (order matters).
The posted ids are saved after every send, so a run that fails part way leaves
no untracked message: the next /post edits what was sent and sends the rest.
The channel and the {#name} links are the live channels, never an archived
namesake.
"""

from __future__ import annotations

import contextlib
import json
import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina.permissions import MODERATOR, moderator_only
from vezina.posts import (
    AUTO_DOCUMENTS,
    DOCUMENTS,
    document_path,
    link_channels,
    plan_edits,
    split_document,
)
from vezina.services.guild import live_text_channel, live_text_channels
from vezina.services.text import NO_PINGS

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)


def kv_key(name: str) -> str:
    return f"posts:{name}"


async def fetch_posted(channel: Any, ids: list[int]) -> list[Any] | None:
    """The posted messages, or None if any is gone."""
    messages = []
    for message_id in ids:
        try:
            messages.append(await channel.fetch_message(message_id))
        except discord.NotFound:
            return None
    return messages


async def publish(bot: Any, guild: discord.Guild, name: str) -> str:
    """Post or update document `name`; returns a short report."""
    path = document_path(bot.config.posts.dir, name)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return f"Can't read {path}."
    by_name = {c.name: c.id for c in live_text_channels(guild)}
    parts = split_document(link_channels(text, by_name.get))
    if not parts:
        return f"{path} is empty."
    channel_name = DOCUMENTS[name]
    channel = live_text_channel(guild, channel_name)
    if channel is None:
        return f"#{channel_name} not found; run /setup."
    stored = json.loads(await bot.db.kv_get(kv_key(name)) or "{}")
    old: list[Any] = []
    if stored.get("channel") == channel.id:
        found = await fetch_posted(channel, stored.get("messages", []))
        if found is None:  # one was deleted by hand: start over, in order
            for message_id in stored.get("messages", []):
                with contextlib.suppress(discord.HTTPException):
                    await channel.get_partial_message(message_id).delete()
        else:
            old = found
    edit, send, delete = plan_edits(len(old), parts)
    edited = 0
    for message, text in zip(old[:edit], parts[:edit], strict=True):
        if message.content != text:
            await message.edit(content=text, suppress=True)
            edited += 1
    posted = [m.id for m in old[:edit]]

    async def save() -> None:
        await bot.db.kv_set(kv_key(name), json.dumps({"channel": channel.id, "messages": posted}))

    for text in parts[edit:]:
        sent = await channel.send(text, allowed_mentions=NO_PINGS, suppress_embeds=True)
        posted.append(sent.id)
        await save()  # a later send failing must not leave this one untracked
    for message in old[edit:]:
        try:
            await message.delete()
        except discord.HTTPException:
            log.warning("could not delete old %s message %s", name, message.id)
    await save()
    return (
        f"{name} in {channel.mention}: {len(parts)} message(s); "
        f"{edited} edited, {send} new, {delete} removed."
    )


async def auto_documents_step(bot: Any, guild: discord.Guild) -> str | None:
    """/setup step: post or update the documents that don't wait for /post
    (#exile's), when their file exists."""
    reports = []
    for name in AUTO_DOCUMENTS:
        if document_path(bot.config.posts.dir, name).exists():
            reports.append(await publish(bot, guild, name))
    return "; ".join(reports) or None


class Posts(commands.Cog):
    setup_steps = ((23, auto_documents_step),)  # after exile (22): run by /setup

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    @app_commands.command(name="post", description="Post or update a document (content/*.md)")
    @app_commands.describe(document="Which document (content/<name>.md)")
    @app_commands.choices(document=[app_commands.Choice(name=n, value=n) for n in DOCUMENTS])
    @app_commands.guild_only()
    @app_commands.default_permissions(MODERATOR)
    @moderator_only()
    async def post(self, interaction: discord.Interaction, document: str) -> None:
        assert interaction.guild is not None
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            text = await publish(self.bot, interaction.guild, document)
        except discord.HTTPException as exc:
            log.exception("/post %s failed", document)
            text = f"Discord refused: {exc.text or exc}"
        await interaction.followup.send(text, ephemeral=True)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Posts(bot))
