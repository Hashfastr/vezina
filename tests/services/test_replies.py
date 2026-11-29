from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_interaction
from vezina.services.replies import reply, reply_late


def interaction(followup_error=None, channel=None):
    """Deferred, as reply_late expects."""
    inter = fake_interaction(done=True, channel=channel)
    inter.followup.send.side_effect = followup_error
    return inter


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


def fresh_interaction(done):
    return fake_interaction(done=done)


async def test_reply_answers_privately():
    inter = fresh_interaction(done=False)
    await reply(inter, "hi")
    inter.response.send_message.assert_awaited_once_with("hi", ephemeral=True)
    inter.followup.send.assert_not_awaited()


async def test_reply_follows_up_once_answered_or_deferred():
    inter = fresh_interaction(done=True)
    none = discord.AllowedMentions.none()
    await reply(inter, "hi", allowed_mentions=none)
    inter.followup.send.assert_awaited_once_with("hi", ephemeral=True, allowed_mentions=none)
    inter.response.send_message.assert_not_awaited()
