from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord

from vezina.moderation import member_reports as mr

REPORTER = SimpleNamespace(mention="<@7>", id=7)
REPORTED = SimpleNamespace(mention="<@42>", id=42)


def field(embed: discord.Embed, name: str) -> str:
    value = next(f.value for f in embed.fields if f.name == name)
    assert value is not None
    return value


def test_refusal_yourself_and_the_bot():
    assert mr.refusal(7, 7, 1) == mr.REPORTED_SELF
    assert mr.refusal(7, 1, 1) == mr.REPORTED_BOT
    assert mr.refusal(7, 42, 1) is None
    assert mr.refusal(7, 42, None) is None  # bot not logged in yet: only yourself refused


def test_too_many_text_says_the_limit_and_the_wait():
    assert mr.too_many_text(timedelta(minutes=6, seconds=20)) == (
        "You can send 3 reports every 10 minutes. You can send another in 6 min."
    )
    assert mr.too_many_text(timedelta(seconds=5)).endswith("in 1 min.")


def test_latest_message_url_falls_back_to_the_channel():
    channel = MagicMock(spec=discord.TextChannel)
    channel.last_message_id = 99
    channel.get_partial_message.return_value.jump_url = "https://discord.com/channels/1/2/99"
    assert mr.latest_message_url(channel) == "https://discord.com/channels/1/2/99"
    channel.get_partial_message.assert_called_once_with(99)
    channel.last_message_id = None
    channel.jump_url = "https://discord.com/channels/1/2"
    assert mr.latest_message_url(channel) == "https://discord.com/channels/1/2"
    partial = SimpleNamespace(jump_url="https://discord.com/channels/1/3")  # no last_message_id
    assert mr.latest_message_url(partial) == "https://discord.com/channels/1/3"


def test_embed_names_who_whom_and_where():
    embed = mr.member_report_embed(REPORTER, REPORTED, "<#5>", "https://jump", "they were rude")
    assert embed.title == mr.TITLE
    assert embed.description == "> they were rude"
    assert field(embed, "Reported") == "<@42> (`42`)"
    assert field(embed, "By") == "<@7> (`7`)"
    assert field(embed, "Channel") == "<#5> - [latest message](https://jump)"


def test_embed_without_a_message():
    for text in (None, "", "  \n "):
        embed = mr.member_report_embed(REPORTER, REPORTED, "<#5>", "https://jump", text)
        assert embed.description == mr.NO_MESSAGE


def test_message_is_quoted_and_defanged():
    text = "look [here](https://evil.gg/x)\n\n<@42> @everyone"
    assert mr.quoted_message(text) == (
        "> look here (https\\[:\\]//evil\\[.\\]gg/x)\n>\n> \\<@42> @\u200beveryone"
    )
