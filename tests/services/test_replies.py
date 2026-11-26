from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from vezina.services.replies import reply_late


def interaction(followup_error=None, channel=None):
    send = AsyncMock(side_effect=followup_error)
    return cast(Any, SimpleNamespace(followup=SimpleNamespace(send=send), channel=channel))


async def test_replies_ephemerally():
    inter = interaction()
    await reply_late(inter, "done")
    inter.followup.send.assert_awaited_once_with("done", ephemeral=True)


async def test_expired_token_falls_back_to_the_channel():
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    expired = discord.NotFound(MagicMock(status=404), "Unknown Webhook")
    await reply_late(interaction(expired, channel), "done")
    channel.send.assert_awaited_once()
    assert channel.send.await_args.args == ("done",)
    assert channel.send.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []


async def test_no_channel_to_fall_back_to_reraises():
    expired = discord.NotFound(MagicMock(status=404), "Unknown Webhook")
    with pytest.raises(discord.NotFound):
        await reply_late(interaction(expired, None), "done")
