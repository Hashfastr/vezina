from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from tests.fakes import not_found
from vezina.services.refs import fetch_ref, format_ref, message_in, parse_ref, same_embed


def test_refs_roundtrip():
    assert parse_ref(format_ref(1, 2)) == (1, 2)
    assert parse_ref(None) is None
    assert parse_ref("") is None
    assert parse_ref("garbage") is None
    assert parse_ref("1:x") is None
    assert parse_ref("1:2:3") is None


def test_message_in_only_matches_the_channel():
    assert message_in("10:55", 10) == 55
    assert message_in("10:55", 11) is None
    assert message_in(None, 10) is None
    assert message_in("garbage", 10) is None  # malformed: treated as missing
    assert message_in("10:", 10) is None


async def test_fetch_ref_reads_only_its_channel_and_forgets_deleted_messages():
    message = SimpleNamespace(id=55)
    channel = SimpleNamespace(id=10, fetch_message=AsyncMock(return_value=message))
    assert await fetch_ref(channel, (10, 55)) is message
    assert await fetch_ref(channel, (11, 55)) is None  # another channel's (it was replaced)
    assert await fetch_ref(channel, None) is None
    channel.fetch_message.side_effect = not_found()
    assert await fetch_ref(channel, (10, 55)) is None
    assert channel.fetch_message.await_count == 2


def test_same_embed_compares_title_and_description():
    embed = discord.Embed(title="T", description="D", colour=1)
    shown = SimpleNamespace(embeds=[discord.Embed(title="T", description="D", colour=2)])
    assert same_embed(shown, embed)
    assert not same_embed(
        SimpleNamespace(embeds=[discord.Embed(title="T", description="X")]), embed
    )
    assert not same_embed(
        SimpleNamespace(embeds=[discord.Embed(title="X", description="D")]), embed
    )
    assert not same_embed(SimpleNamespace(embeds=[]), embed)
