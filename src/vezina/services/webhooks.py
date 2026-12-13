"""Webhook helpers shared by the game-channel features.

`session_or_client` is either a discord Client (the bot; its HTTP session is
reused) or an aiohttp.ClientSession.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

import discord

DEFAULT_USERNAME = "Vezina"


async def channel_webhook(db: Any, key: str, channel: Any, reason: str) -> str:
    """URL of the bot's webhook for `channel`, stored in kv under `key`.

    The channel id is stored with the URL: if the channel was archived and a new
    one made under the same name, the old webhook would keep posting into the
    archived copy, so a different channel gets a fresh webhook."""
    raw = await db.kv_get(key)
    try:
        stored = json.loads(raw) if raw else None
    except ValueError:
        stored = None  # older plain-URL value: channel unknown, replace it
    if isinstance(stored, dict) and stored.get("channel_id") == channel.id:
        return stored["url"]
    url = (await channel.create_webhook(name=DEFAULT_USERNAME, reason=reason)).url
    await db.kv_set(key, json.dumps({"url": url, "channel_id": channel.id}))
    return url


async def forget_channel_webhook(db: Any, key: str) -> None:
    """Drop the stored webhook under `key` (it was deleted): the next
    channel_webhook call makes a new one."""
    await db.kv_delete(key)


_RESERVED = ("discord", "clyde")  # Discord rejects webhook names containing these


def member_webhook_name(display_name: str, suffix: str) -> str:
    """A webhook username Discord accepts that still reads as the member, marked
    with `suffix` as a repost so a member nicknamed "Vezina" or "Moderator" can't
    pass for staff."""
    name = (display_name.strip()[: 80 - len(suffix)] or "member") + suffix
    for word in _RESERVED:
        lowered = name.lower()
        while word in lowered:
            i = lowered.index(word)
            name = name[:i] + name[i] + "\u200b" + name[i + 1 :]
            lowered = name.lower()
    return name[:80]


def _webhook(session_or_client: Any, url: str) -> discord.Webhook:
    if isinstance(session_or_client, discord.Client):
        return discord.Webhook.from_url(url, client=session_or_client)
    return discord.Webhook.from_url(url, session=session_or_client)


async def send_webhook(
    session_or_client: Any,
    url: str,
    *,
    embed: discord.Embed | None = None,
    embeds: list[discord.Embed] | None = None,
    content: str | None = None,
    username: str = DEFAULT_USERNAME,
    avatar_url: str | None = None,
    file: discord.File | None = None,
    files: list[discord.File] | None = None,
    thread: discord.abc.Snowflake | None = None,
    allowed_mentions: discord.AllowedMentions | None = None,
    wait: bool = False,
) -> discord.WebhookMessage | None:
    """Post a message through the webhook at `url` (into `thread`, a thread of the
    webhook's channel, if given); with `wait`, return the message."""
    kwargs: dict[str, Any] = {"username": username}
    if embed is not None:
        kwargs["embed"] = embed
    if embeds:
        kwargs["embeds"] = embeds
    if content is not None:
        kwargs["content"] = content
    if avatar_url is not None:
        kwargs["avatar_url"] = avatar_url
    if file is not None:
        kwargs["file"] = file
    if files:
        kwargs["files"] = files
    if thread is not None:
        kwargs["thread"] = thread
    if allowed_mentions is not None:
        kwargs["allowed_mentions"] = allowed_mentions
    if wait:
        kwargs["wait"] = True
    return await _webhook(session_or_client, url).send(**kwargs)


async def edit_webhook_message(
    session_or_client: Any,
    url: str,
    message_id: int,
    *,
    embed: discord.Embed,
    file: discord.File | None = None,
    drop_files: bool = False,
) -> None:
    """Replace the embed of a message the webhook at `url` posted. With `file`,
    the message's attachments are replaced by it (for attachment:// images);
    `drop_files` removes them."""
    kwargs: dict[str, Any] = {"embed": embed}
    if file is not None:
        kwargs["attachments"] = [file]
    elif drop_files:
        kwargs["attachments"] = []
    await _webhook(session_or_client, url).edit_message(message_id, **kwargs)


async def delete_webhook(session_or_client: Any, url: str, *, reason: str) -> None:
    """Delete the webhook at `url`; an already-deleted webhook is fine."""
    with contextlib.suppress(discord.NotFound):
        await _webhook(session_or_client, url).delete(reason=reason)
