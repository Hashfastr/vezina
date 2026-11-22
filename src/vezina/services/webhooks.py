"""Webhook helpers shared by the game-channel features.

`session_or_client` is either a discord Client (the bot; its HTTP session is
reused) or an aiohttp.ClientSession.
"""

from __future__ import annotations

import contextlib
from typing import Any

import discord

DEFAULT_USERNAME = "Vezina"


def _webhook(session_or_client: Any, url: str) -> discord.Webhook:
    if isinstance(session_or_client, discord.Client):
        return discord.Webhook.from_url(url, client=session_or_client)
    return discord.Webhook.from_url(url, session=session_or_client)


async def send_webhook(
    session_or_client: Any,
    url: str,
    *,
    embed: discord.Embed | None = None,
    content: str | None = None,
    username: str = DEFAULT_USERNAME,
    avatar_url: str | None = None,
    file: discord.File | None = None,
    allowed_mentions: discord.AllowedMentions | None = None,
    wait: bool = False,
) -> discord.WebhookMessage | None:
    """Post a message through the webhook at `url`; with `wait`, return the message."""
    kwargs: dict[str, Any] = {"username": username}
    if embed is not None:
        kwargs["embed"] = embed
    if content is not None:
        kwargs["content"] = content
    if avatar_url is not None:
        kwargs["avatar_url"] = avatar_url
    if file is not None:
        kwargs["file"] = file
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
