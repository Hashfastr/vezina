"""cogs.praise with fakes: thanks and insults aimed at Vezina get a reaction
and one #mod-log entry (the messages before it, a jump link), within the flood
guard; trophy talk, others' thanks, bots, webhooks and DMs get nothing; what
Discord refuses is logged, never raised."""

import itertools
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from tests.fakes import fake_channel, fake_guild, not_found
from vezina import names
from vezina.cogs import modlog as modlog_cog
from vezina.cogs import praise as cog_mod
from vezina.config import Config, ModerationConfig, PraiseConfig
from vezina.moderation.wordlists import DATA_DIR
from vezina.modlog.format import UNREAD, stamp
from vezina.modlog.journal import Journal
from vezina.praise.detector import PraiseDetector

BOT = 99  # the bot's user id
ROLE = 98  # its role's
AT = datetime(2026, 12, 26, 20, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
DETECTOR = PraiseDetector.load(DATA_DIR)  # the shipped phrase lists
_ids = itertools.count(1000)


class Channel:
    """A text channel or thread with a history: `earlier` oldest first,
    served newest first like Discord; `error` is raised on reading it."""

    def __init__(
        self,
        cid: int = 10,
        earlier=(),
        error: Exception | None = None,
        name: str = "general",
        parent: Any = None,
    ) -> None:
        self.id = cid
        self.earlier = list(earlier)
        self.error = error
        self.name = name
        self.parent = parent  # a thread's channel
        self.reads: list[tuple[int, int]] = []  # (limit, before id)

    def history(self, *, limit: int, before: Any):
        self.reads.append((limit, before.id))
        return self._history(limit)

    async def _history(self, limit: int):
        if self.error is not None:
            raise self.error
        for m in reversed(self.earlier[-limit:]):
            yield m


@pytest.fixture
def env(tmp_path):
    log_channel = fake_channel("mod-log", channel_id=77)
    guild = fake_guild(channels=[log_channel])
    guild.me = SimpleNamespace(id=BOT, display_name="Vezina")
    guild.self_role = SimpleNamespace(id=ROLE)
    bot: Any = SimpleNamespace(
        config=Config(),
        journal=Journal(tmp_path / "j.jsonl"),
        user=SimpleNamespace(id=BOT),
        guilds=[guild],
        get_guild=lambda _: guild,
    )
    modlog = modlog_cog.ModLog(bot)
    bot.get_cog = lambda name: modlog if name == modlog_cog.COG_NAME else None
    return SimpleNamespace(
        cog=cog_mod.Praise(bot, DETECTOR),
        bot=bot,
        guild=guild,
        modlog=modlog,
        log_channel=log_channel,
        channel=Channel(),
        path=tmp_path,
    )


def configure(env, **praise: Any) -> None:
    """Set [praise] settings and rebuild the cog (its flood guard reads them)."""
    env.bot.config = Config(praise=PraiseConfig(**praise))
    env.cog = cog_mod.Praise(env.bot, DETECTOR)


def message(
    env,
    content: str,
    *,
    author: int = 7,
    at: datetime = AT,
    channel: Any = None,
    bot: bool = False,
    webhook_id: int | None = None,
    guild: bool = True,
    reply_to: Any = None,
    files: int = 0,
    embeds=(),
) -> Any:
    channel = channel or env.channel
    mid = next(_ids)
    return SimpleNamespace(
        id=mid,
        content=content,
        author=SimpleNamespace(id=author, bot=bot, name=f"member {author}"),
        created_at=at,
        guild=env.guild if guild else None,
        channel=channel,
        webhook_id=webhook_id,
        jump_url=f"https://discord.com/channels/1/{channel.id}/{mid}",
        reference=None if reply_to is None else SimpleNamespace(resolved=reply_to),
        attachments=[SimpleNamespace(filename=f"{i}.png") for i in range(files)],
        embeds=list(embeds),
        add_reaction=AsyncMock(),
    )


def posted_by(author: int) -> Any:
    """A message a reply points at (discord.py resolves it to a Message)."""
    replied = MagicMock(spec=discord.Message)
    replied.author = SimpleNamespace(id=author)
    return replied


def forbidden() -> discord.Forbidden:
    return discord.Forbidden(MagicMock(status=403), "Missing Permissions")


def journal(env) -> list[dict]:
    path = env.path / "j.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def entries(env) -> list[list[str]]:
    """Each queued #mod-log entry's lines, without the time stamp #mod-log adds."""
    return [e.split(" ", 1)[1].splitlines() for e in env.modlog.pending]


def chat(env) -> list[Any]:
    """Six earlier messages in the channel, the bot's goal post (an embed) among them."""
    goal = discord.Embed(title="🚨 GOAL! Jets 2-1", description="Connor (12)")
    env.channel.earlier = [
        message(env, "first, not quoted", author=1, at=AT - 9 * MINUTE),
        message(env, "here we go", author=8, at=AT - 5 * MINUTE),
        message(env, "", author=BOT, at=AT - 4 * MINUTE, embeds=[goal]),
        message(env, "what a snipe", author=8, at=AT - 3 * MINUTE, files=2),
        message(env, "LETS GO", author=9, at=AT - 2 * MINUTE),
        message(env, "is the bot fast or what", author=8, at=AT - MINUTE),
    ]
    return env.channel.earlier


async def test_praise_gets_a_heart_and_a_mod_log_entry_with_the_messages_before_it(env):
    chat(env)
    said = message(env, "thanks vezina!")
    await env.cog.on_clean_message(said)
    said.add_reaction.assert_awaited_once_with("❤️")
    assert env.channel.reads == [(5, said.id)]
    (lines,) = entries(env)
    assert lines == [
        f"💖 <@7> thanked Vezina in <#10> · {said.jump_url}",
        f"> {stamp(AT - 5 * MINUTE)} <@8>: here we go",
        f"> {stamp(AT - 4 * MINUTE)} <@{BOT}>: 🚨 GOAL! Jets 2-1 · Connor (12)",
        f"> {stamp(AT - 3 * MINUTE)} <@8>: what a snipe +2 files",
        f"> {stamp(AT - 2 * MINUTE)} <@9>: LETS GO",
        f"> {stamp(AT - MINUTE)} <@8>: is the bot fast or what",
        f"> {stamp(AT)} <@7>: thanks vezina!",
    ]
    (row,) = journal(env)
    assert row["kind"] == "vezina_praise"
    assert (row["user_id"], row["channel_id"], row["message_id"]) == (7, 10, said.id)
    assert row["line"].splitlines() == lines


async def test_an_insult_gets_a_sad_face_and_the_same_entry(env):
    chat(env)
    said = message(env, "fuck off vezina")
    await env.cog.on_clean_message(said)
    said.add_reaction.assert_awaited_once_with("😢")
    (lines,) = entries(env)
    assert lines[0] == f"💔 <@7> insulted Vezina in <#10> · {said.jump_url}"
    assert len(lines) == 7 and lines[-1] == f"> {stamp(AT)} <@7>: fuck off vezina"
    assert journal(env)[0]["kind"] == "vezina_insult"


async def test_webhook_posts_before_it_are_quoted_by_the_name_they_show(env):
    """A game post or a fixed link: a mention of the webhook's id shows nothing."""
    game = message(env, "🚨 GOAL!", author=4242, at=AT - MINUTE, webhook_id=4242)
    game.author.name = "Vezina"
    env.channel.earlier = [game]
    said = message(env, "thanks vezina")
    await env.cog.on_clean_message(said)
    (lines,) = entries(env)
    assert lines[1:] == [
        f"> {stamp(AT - MINUTE)} Vezina: 🚨 GOAL!",
        f"> {stamp(AT)} <@7>: thanks vezina",
    ]


async def test_the_entry_fits_one_message_and_pings_no_one(env):
    loud = "@everyone <@5> <@&6> free nitro https://evil.gg/claim " + "a.bc " * 400
    env.channel.earlier = [message(env, loud, author=8, files=3) for _ in range(5)]
    await env.cog.on_clean_message(message(env, "thank you vezina " + loud))
    await env.modlog.post_pending()
    (call,) = env.log_channel.send.await_args_list
    text = call.args[0]
    assert len(text) <= 2000 and text.count("\n") == 6
    assert call.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    assert "@everyone" not in text and "\\<@5>" in text and "\\<@&6>" in text
    assert "evil.gg" not in text  # defanged: evil[.]gg


async def test_repeated_praise_reacts_every_time_but_logs_once_per_cooldown(env):
    first, again, later = (
        message(env, "thanks vezina", at=AT),
        message(env, "ty vezina", at=AT + 9 * MINUTE),
        message(env, "thank you vezina", at=AT + 11 * MINUTE),
    )
    other = message(env, "fuck you vezina", author=8, at=AT + MINUTE)
    for said in (first, again, other, later):
        await env.cog.on_clean_message(said)
        said.add_reaction.assert_awaited_once()
    assert [lines[-1].split(": ", 1)[1] for lines in entries(env)] == [
        "thanks vezina",
        "fuck you vezina",  # another member: their own cooldown
        "thank you vezina",  # 11 minutes on
    ]
    assert env.channel.reads == [(5, first.id), (5, other.id), (5, later.id)]


async def test_no_cooldown_logs_every_time_and_context_messages_is_how_many(env):
    configure(env, log_cooldown_minutes=0, context_messages=2)
    chat(env)
    for _ in range(3):
        await env.cog.on_clean_message(message(env, "good bot vezina"))
    assert len(entries(env)) == 3
    assert all(len(lines) == 4 for lines in entries(env))  # header, 2 earlier, the message
    configure(env, context_messages=0)
    env.channel.reads.clear()
    env.modlog.pending.clear()
    await env.cog.on_clean_message(message(env, "good bot vezina"))
    assert env.channel.reads == []
    (lines,) = entries(env)
    assert len(lines) == 2


@pytest.mark.parametrize(
    "content",
    [
        "Hellebuyck won the Vezina",
        "Vezina voting is a joke, thanks",
        "thank you Vezina voters",
        "Hellebuyck's Vezina was deserved, love you Helly",
        "Vezina-calibre goaltending tonight, good job",
        "Hellebuyck for Vezina, thank you",
        "thanks bob",
        "thanks <@5>",
        "vezina is down again",
        "ty, vezina is down again",
        "Vezina? Shut up lol",
        "`thanks vezina` should get a heart",
        'imagine typing "fuck you vezina" to a bot',
        "thanks",  # not a reply: aimed at no one in particular
    ],
)
async def test_trophy_talk_and_thanks_to_others_do_nothing(env, content):
    said = message(env, content)
    await env.cog.on_clean_message(said)
    said.add_reaction.assert_not_awaited()
    assert env.channel.reads == [] and env.modlog.pending == [] and journal(env) == []


@pytest.mark.parametrize(
    "kwargs",
    [{"bot": True}, {"webhook_id": 5}, {"guild": False}],
)
async def test_bots_webhooks_and_dms_are_skipped(env, kwargs):
    said = message(env, "thanks vezina", **kwargs)
    await env.cog.on_clean_message(said)
    said.add_reaction.assert_not_awaited()
    assert env.modlog.pending == []


async def test_nothing_when_switched_off(env):
    configure(env, enabled=False)
    said = message(env, "thanks vezina")
    await env.cog.on_clean_message(said)
    said.add_reaction.assert_not_awaited()
    assert env.modlog.pending == []


async def test_flagged_messages_count_too(env):
    """A LOW verdict (a quiet report) leaves the message up."""
    said = message(env, "fuck you vezina")
    await env.cog.on_clean_message(said, flagged=True)
    said.add_reaction.assert_awaited_once_with("😢")


async def test_a_bare_thanks_is_enough_in_a_reply_to_the_bot(env):
    said = message(env, "thanks!", reply_to=posted_by(BOT))
    await env.cog.on_clean_message(said)
    said.add_reaction.assert_awaited_once_with("❤️")
    rude = message(env, "fuck off", author=8, reply_to=posted_by(BOT))
    await env.cog.on_clean_message(rude)
    rude.add_reaction.assert_awaited_once_with("😢")
    # to a member's message, to its webhooks' posts (a game post, a fixed link),
    # to a deleted message: not aimed at it
    deleted = MagicMock(spec=discord.DeletedReferencedMessage)
    for replied in (posted_by(5), posted_by(4242), deleted):
        other = message(env, "thanks!", author=9, reply_to=replied)
        await env.cog.on_clean_message(other)
        other.add_reaction.assert_not_awaited()


@pytest.mark.parametrize("name", [names.FEEDBACK, names.MOD_REPORTS, names.MOD_LOG])
async def test_a_reply_to_members_words_the_bot_posted_is_not_aimed_at_it(env, name):
    """A reply "thanks!" to anonymous feedback answers its author, not the bot."""
    relay = Channel(cid=55, name=name)
    thread = Channel(cid=56, name="a report", parent=relay)
    for channel in (relay, thread):
        said = message(env, "thanks!", channel=channel, reply_to=posted_by(BOT))
        await env.cog.on_clean_message(said)
        said.add_reaction.assert_not_awaited()
    named = message(env, "thanks vezina", channel=relay)  # naming it still counts
    await env.cog.on_clean_message(named)
    named.add_reaction.assert_awaited_once_with("❤️")


async def test_its_mentions_aliases_and_server_nickname_name_it(env):
    for content in (
        f"<@{BOT}> thanks",
        f"thanks <@!{BOT}>",
        f"<@&{ROLE}> ty",
        f"<@{BOT}> can you post the lineup? ty",  # opening with its mention: said to it
    ):
        said = message(env, content)
        await env.cog.on_clean_message(said)
        said.add_reaction.assert_awaited_once_with("❤️")
    env.guild.me.display_name = "Zamboni"
    said = message(env, "thanks zamboni")
    await env.cog.on_clean_message(said)
    said.add_reaction.assert_awaited_once_with("❤️")
    configure(env, aliases=("vez",))
    said = message(env, "fuck off vez")
    await env.cog.on_clean_message(said)
    said.add_reaction.assert_awaited_once_with("😢")


async def test_configured_emojis_are_used(env):
    configure(env, praise_emoji="🥰", insult_emoji="<:sadvez:123456789012345678>")
    nice, rude = message(env, "ty vezina"), message(env, "bad bot vezina", author=8)
    await env.cog.on_clean_message(nice)
    await env.cog.on_clean_message(rude)
    nice.add_reaction.assert_awaited_once_with("🥰")
    rude.add_reaction.assert_awaited_once_with("<:sadvez:123456789012345678>")


@pytest.mark.parametrize(
    "error",
    [forbidden(), not_found("Unknown Message"), discord.HTTPException(MagicMock(status=500), "")],
)
async def test_a_refused_reaction_is_logged_and_the_entry_still_made(env, caplog, error):
    """No Add Reactions / Read Message History, or the message deleted meanwhile."""
    chat(env)
    said = message(env, "thanks vezina")
    said.add_reaction.side_effect = error
    with caplog.at_level(logging.WARNING, logger=cog_mod.__name__):
        await env.cog.on_clean_message(said)
    assert "could not react to message" in caplog.text
    (lines,) = entries(env)
    assert len(lines) == 7


async def test_unreadable_history_is_logged_and_said_in_the_entry(env, caplog):
    env.channel.error = forbidden()  # no Read Message History
    said = message(env, "thanks vezina")
    with caplog.at_level(logging.WARNING, logger=cog_mod.__name__):
        await env.cog.on_clean_message(said)
    said.add_reaction.assert_awaited_once()
    assert "could not read the messages before" in caplog.text
    (lines,) = entries(env)
    assert lines[1:] == [UNREAD, f"> {stamp(AT)} <@7>: thanks vezina"]


async def test_in_a_thread_its_own_history_and_link(env):
    thread = Channel(cid=4444, earlier=[message(env, "sick goal", author=8, at=AT - MINUTE)])
    said = message(env, "good job vezina", channel=thread)
    await env.cog.on_clean_message(said)
    assert thread.reads == [(5, said.id)]
    (lines,) = entries(env)
    assert lines[0] == f"💖 <@7> thanked Vezina in <#4444> · {said.jump_url}"
    assert lines[1] == f"> {stamp(AT - MINUTE)} <@8>: sick goal"


async def test_without_the_mod_log_cog_the_entry_is_still_journaled(env):
    env.bot.get_cog = lambda name: None
    said = message(env, "thanks vezina")
    await env.cog.on_clean_message(said)
    said.add_reaction.assert_awaited_once()
    assert [r["kind"] for r in journal(env)] == ["vezina_praise"]


async def test_the_phrase_lists_come_from_the_datasets_dir(env, tmp_path):
    (tmp_path / "praise.txt").write_text("# local\nwoohoo\n")
    env.bot.config = Config(moderation=ModerationConfig(datasets_dir=str(tmp_path)))
    cog = cog_mod.Praise(env.bot)
    said, shipped = message(env, "woohoo vezina"), message(env, "thanks vezina")
    await cog.on_clean_message(said)
    await cog.on_clean_message(shipped)
    said.add_reaction.assert_awaited_once_with("❤️")
    shipped.add_reaction.assert_not_awaited()  # not in this directory's list
