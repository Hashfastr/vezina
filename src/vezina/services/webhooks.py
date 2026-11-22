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
) -> None:
    """Post a message through the webhook at `url`."""
    kwargs: dict[str, Any] = {"username": username}
    if embed is not None:
        kwargs["embed"] = embed
    if content is not None:
        kwargs["content"] = content
    if avatar_url is not None:
        kwargs["avatar_url"] = avatar_url
    await _webhook(session_or_client, url).send(**kwargs)


async def delete_webhook(session_or_client: Any, url: str, *, reason: str) -> None:
    """Delete the webhook at `url`; an already-deleted webhook is fine."""
    with contextlib.suppress(discord.NotFound):
        await _webhook(session_or_client, url).delete(reason=reason)
