"""Passive praise: Vezina reacts to thanks and insults aimed at it, and logs them.

A message moderation leaves up (`on_clean_message`: one it removes gets no
heart) that thanks or insults the bot (vezina.praise.detector, with
datasets/praise.txt and insults.txt) gets `[praise] praise_emoji` (❤️) or
`insult_emoji` (😢), and #mod-log an entry (vezina.modlog.format.praise_entry):
who, where, a jump link, the `context_messages` (5) messages before it, oldest
first (the bot's own too: they're often what is thanked or cursed; a webhook's
post by the name it shows), and the message itself; journaled as vezina_praise
/ vezina_insult. At most one entry per member every `log_cooldown_minutes`
(10, in memory); the reaction is still added. Bots, webhooks and DMs are
skipped.

The bot is named by "Vezina", the [praise] aliases, its server nickname and
its or its role's @mention; a reply to one of its own messages is aimed at it
(not one to its webhooks' posts: a game post or a member's fixed link isn't the
bot speaking; nor one in RELAY_CHANNELS, where its posts carry members' words:
anonymous feedback, reports, the log). Reacting needs Add Reactions and Read
Message History, the earlier messages Read Message History: what Discord
refuses (a missing permission, a message deleted meanwhile) is logged, never
raised, and the entry says when the earlier messages couldn't be read.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from vezina import names
from vezina.moderation.messages import message_files, message_text
from vezina.moderation.wordlists import datasets_dir
from vezina.modlog import record
from vezina.modlog.format import Quote, praise_entry
from vezina.praise.detector import INSULT, PRAISE, PraiseDetector
from vezina.services.cooldowns import Cooldown

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
COG_NAME = "Praise"
JOURNAL_KINDS = {PRAISE: "vezina_praise", INSULT: "vezina_insult"}
# where the bot's posts carry members' words: a reply there answers the member
RELAY_CHANNELS = frozenset({names.FEEDBACK, names.MOD_REPORTS, names.MOD_LOG})


def other_names(aliases: Iterable[str], guild: discord.Guild) -> tuple[str, ...]:
    """What else members call the bot: the [praise] aliases and its name in
    the server (its nickname, else its own); "vezina" always counts."""
    me = guild.me
    return (*aliases, me.display_name) if me is not None else tuple(aliases)


def mention_ids(user_id: int, guild: discord.Guild) -> set[int]:
    """Whose mentions name the bot: its own and its role's (Discord offers
    both for "@Vezina")."""
    role = guild.self_role
    return {user_id, role.id} if role is not None else {user_id}


def replies_to(message: discord.Message, user_id: int) -> bool:
    """Whether `message` replies to one of the bot's own messages (a deleted
    one is unknown: not aimed at it)."""
    reference = message.reference
    replied = reference.resolved if reference is not None else None
    return isinstance(replied, discord.Message) and replied.author.id == user_id


def relays_members(channel: Any) -> bool:
    """Whether `channel` (or a thread's parent) is one of RELAY_CHANNELS, where
    a reply to the bot answers the member whose words it posted ("thanks!" to
    anonymous feedback)."""
    parent = getattr(channel, "parent", None)
    return any(getattr(c, "name", None) in RELAY_CHANNELS for c in (channel, parent))


def shown_text(message: Any) -> str:
    """What a quote shows of `message`: what it says (`message_text`: its
    text, a forward's, a poll's, an app reply's embeds), else its own embeds'
    titles and descriptions (the bot's posts are often only an embed)."""
    if text := message_text(message):
        return text
    parts = [p for e in message.embeds if e.type == "rich" for p in (e.title, e.description) if p]
    return " · ".join(parts)


def quote(message: Any) -> Quote:
    """`message` as a praise entry quotes it: author (a webhook's post by the
    name it shows: a mention of the webhook shows nothing), time, text, files."""
    files = len(message_files(message))
    name = message.author.name if message.webhook_id else None
    return Quote(message.author.id, message.created_at, shown_text(message), files, name)


class Praise(commands.Cog, name=COG_NAME):
    def __init__(self, bot: Vezina, detector: PraiseDetector | None = None) -> None:
        self.bot = bot
        self.detector = detector or PraiseDetector.load(
            datasets_dir(bot.config.moderation.datasets_dir)
        )
        # when each member's last #mod-log entry was (the flood guard)
        self.logged = Cooldown(timedelta(minutes=bot.config.praise.log_cooldown_minutes))

    @commands.Cog.listener()
    async def on_clean_message(self, message: discord.Message, flagged: bool = False) -> None:
        """React to thanks or an insult aimed at the bot and log it (flagged
        LOW messages too: they stay up)."""
        config = self.bot.config.praise
        guild, me = message.guild, self.bot.user
        if not config.enabled or guild is None or me is None:
            return
        if message.webhook_id or message.author.bot:
            return
        kind = self.detector.classify(
            message.content,
            other_names(config.aliases, guild),
            bot_ids=mention_ids(me.id, guild),
            replied=replies_to(message, me.id) and not relays_members(message.channel),
        )
        if kind is None:
            return
        await self.react(message, config.insult_emoji if kind == INSULT else config.praise_emoji)
        if self.logged.wait(message.author.id, message.created_at) is not None:
            return  # logged a moment ago: the reaction is enough
        earlier = await self.earlier(message, config.context_messages)
        entry = praise_entry(
            message.author.id,
            message.channel.id,
            message.jump_url,
            earlier,
            quote(message),
            insult=kind == INSULT,
        )
        record(
            self.bot,
            JOURNAL_KINDS[kind],
            entry,
            user_id=message.author.id,
            channel_id=message.channel.id,
            message_id=message.id,
        )

    async def react(self, message: discord.Message, emoji: str) -> None:
        """Add `emoji` to `message`; what Discord refuses is logged."""
        try:
            await message.add_reaction(emoji)
        except discord.HTTPException as exc:  # Forbidden (permissions), NotFound (deleted)...
            log.warning(
                "passive praise: could not react to message %s in channel %s: %s",
                message.id,
                message.channel.id,
                exc,
            )

    async def earlier(self, message: discord.Message, count: int) -> list[Quote] | None:
        """The `count` messages before `message`, oldest first; None (logged)
        when Discord refuses them (no Read Message History)."""
        if count <= 0:
            return []
        try:
            found = [m async for m in message.channel.history(limit=count, before=message)]
        except discord.HTTPException as exc:
            log.warning(
                "passive praise: could not read the messages before %s in channel %s: %s",
                message.id,
                message.channel.id,
                exc,
            )
            return None
        return [quote(m) for m in reversed(found)]


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Praise(bot))
