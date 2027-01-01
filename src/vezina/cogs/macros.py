"""Text macros: !words members type as plain messages (vezina.macros.table).

A message moderation leaves up (`on_clean_message`: one it removes runs
nothing) from a member, not a bot or a webhook, whose first word is a macro
runs it; the rest of the message is ignored. Each member runs at most one
macro every COOLDOWN_SECONDS (in memory); one more meanwhile is ignored
without a word, as is any from an exiled member (no commands for them
either). A macro whose answer is the same for everyone (PACED_ACTIONS) is
answered in a channel at most once every PUBLIC_PACING; others meanwhile are
ignored without a word (not costing their member's cooldown), so many members
typing !score at a goal get one answer, not one each. Answers are replies to
the message that ping no one, skipped once the message is gone (deleted, or
removed by moderation after it was left up).

What a plain message can't have is an answer only its author sees, so:
- !period, !tv and !leaderboard answer in the channel, with what their slash
  command shows (the cogs' own answer methods); !period also keeps /period's
  per-channel pacing, silently;
- !score answers in the channel with /score's image as a spoiler, blurred
  until each reader clicks it, so the channel doesn't see the score at a
  glance (when the image can't be drawn: its text, inside spoiler bars);
- !scoreupdates turns /updates on or off and says so in the channel (the
  updates themselves come by DM);
- !bal/!balance, !bets/!placedbets and !bethistory DM the member their
  /balance, /bets or /bet-history (as with public false), saying so in the
  channel, or, when the DM fails, to use the slash command instead;
- !bet replies with a button (OpenBetSlipButton, persistent) that opens the
  clicker's own /bet panel, whoever typed !bet;
- the rest answer with a set text (deprecated bet commands, !retractbet,
  !report, !nextgame).
The betting macros work only with [parlays] enabled (find_macro).
"""

from __future__ import annotations

import io
import logging
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord.ext import commands

from vezina.bot import bot_of
from vezina.exile import store as exile_store
from vezina.games import store
from vezina.games.command_texts import (
    PERIOD_ELSEWHERE,
    SCORE_ELSEWHERE,
    TV_ELSEWHERE,
    UPDATES_ELSEWHERE,
)
from vezina.games.live_render import ScoreAnswer, spoiler_text
from vezina.games.score_image import FILENAME as SCORE_FILENAME
from vezina.macros.table import Action, Macro, find_macro
from vezina.services.cogs import loaded_cog
from vezina.services.cooldowns import COOLDOWN_SECONDS, Cooldown, wait_text
from vezina.services.replies import reply
from vezina.services.text import NHL_DOWN, NO_PINGS

if TYPE_CHECKING:
    from vezina.bot import Vezina
    from vezina.cogs.game_updates import GameUpdates
    from vezina.cogs.live import Live
    from vezina.cogs.parlays import Parlays
    from vezina.cogs.schedule import Schedule
    from vezina.cogs.stocks import Stocks

log = logging.getLogger(__name__)
COG_NAME = "Macros"
BET_BUTTON_ID = "macro:bet"
SCORE_ALT = "Score (spoiler)"  # !score's image alt text: no score, it's hidden
# a public answer the same for everyone: once per channel and macro every PUBLIC_PACING
PUBLIC_PACING = timedelta(seconds=10)
PACED_ACTIONS = frozenset(
    {Action.PERIOD, Action.SCORE, Action.TV, Action.LEADERBOARD, Action.BET, Action.REPLY}
)
INVALID_FORM_BODY = 50035  # with "In message_reference: Unknown message": the message is gone
BET_PROMPT = "Press the button to open your bet slip: only you see it."
BETTING_OFF = "Betting is off right now."
PANEL_FAILED = "Couldn't open your bet slip; try `/bet`."
# the DM macros: what is sent, and the slash command to use when DMs fail
DM_WHAT = {
    Action.BALANCE: ("your balance", "/balance"),
    Action.OPEN_BETS: ("your open bets", "/bets"),
    Action.BET_HISTORY: ("your betting history", "/bet-history"),
}


def dm_sent_text(what: str) -> str:
    return f"Sent you {what} by DM."


def dms_closed_text(command: str) -> str:
    return f"I can't DM you: your DMs are closed. Use `{command}` instead (only you see it)."


def dm_failed_text(command: str) -> str:
    return f"Couldn't DM you right now. Use `{command}` instead (only you see it)."


class OpenBetSlipButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=re.escape(BET_BUTTON_ID),
):
    """The !bet reply's button: opens the clicker's own bet slip panel
    (Parlays.open_panel), at most once every COOLDOWN_SECONDS per member.
    Persistent: it still works after a restart, and says so when betting is
    off."""

    def __init__(self) -> None:
        super().__init__(
            discord.ui.Button(
                label="Open my bet slip",
                emoji="🎟️",
                style=discord.ButtonStyle.primary,
                custom_id=BET_BUTTON_ID,
            )
        )

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
    ) -> OpenBetSlipButton:
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = bot_of(interaction)
        parlays: Parlays | None = loaded_cog(bot, "Parlays")
        if parlays is None:
            await reply(interaction, BETTING_OFF)
            return
        macros: Macros | None = loaded_cog(bot, COG_NAME)
        if macros is not None:
            wait = macros.panel_opens.wait(interaction.user.id, interaction.created_at)
            if wait is not None:
                await reply(interaction, wait_text(wait.total_seconds()))
                return
        try:
            await parlays.open_panel(interaction)
        except Exception:
            log.exception("opening the bet slip of %s from !bet failed", interaction.user.id)
            await reply(interaction, PANEL_FAILED)


def bet_view() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(OpenBetSlipButton())
    return view


class Macros(commands.Cog, name=COG_NAME):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.used = Cooldown(timedelta(seconds=COOLDOWN_SECONDS))  # any macro
        self.panel_opens = Cooldown(timedelta(seconds=COOLDOWN_SECONDS))  # the !bet button
        # (channel id, the macro's first word) -> when its public answer was last given
        self.answered: dict[tuple[int, str], datetime] = {}

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(OpenBetSlipButton)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(OpenBetSlipButton)

    @commands.Cog.listener()
    async def on_clean_message(self, message: discord.Message, flagged: bool = False) -> None:
        """Run the macro the message starts with (flagged LOW messages too:
        they stay up)."""
        if message.guild is None or message.webhook_id or message.author.bot:
            return
        macro = find_macro(message.content, betting=self.bot.config.parlays.enabled)
        if macro is None or await self.exiled(message.author):
            return
        if self.used.wait(message.author.id, message.created_at) is not None:
            return
        if self.paced(macro, message):
            self.used.forget(message.author.id)  # not answered: not counted
            return
        try:
            await self.run(macro, message)
        except Exception:
            log.exception("macro %s in channel %s failed", macro.words[0], message.channel.id)

    def paced(self, macro: Macro, message: discord.Message) -> bool:
        """Whether the macro's public answer went to this channel less than
        PUBLIC_PACING ago (then it is ignored); otherwise this one is counted."""
        if macro.action not in PACED_ACTIONS:
            return False
        now = message.created_at
        # expired entries are dropped, so channels long quiet don't pile up
        self.answered = {k: t for k, t in self.answered.items() if now - t < PUBLIC_PACING}
        key = (message.channel.id, macro.words[0])
        if key in self.answered:
            return True
        self.answered[key] = now
        return False

    async def exiled(self, author: discord.User | discord.Member) -> bool:
        """Whether `author` is exiled: by the Exiled role or the stored list."""
        role_name = self.bot.config.roles.exiled
        if any(r.name == role_name for r in getattr(author, "roles", ())):
            return True
        db = self.bot.db
        cached = exile_store.cached_is_exiled(db, author.id)
        return cached if cached is not None else await exile_store.is_exiled(db, author.id)

    async def run(self, macro: Macro, message: discord.Message) -> None:
        action = macro.action
        if action == Action.REPLY:
            await self.reply(message, macro.reply)
        elif action == Action.BET:
            await self.reply(message, BET_PROMPT, view=bet_view())
        elif action in DM_WHAT:
            await self.send_by_dm(message, action)
        elif action == Action.LEADERBOARD:
            await self.leaderboard(message)
        else:
            await self.game_macro(message, action)

    async def game_macro(self, message: discord.Message, action: Action) -> None:
        """!period, !score, !tv and !scoreupdates: their slash command's
        answer for the channel's game, else its pointer to game channels."""
        db = self.bot.db
        game_id = await store.game_for_channel(db, message.channel.id)
        row = None if game_id is None else await store.get(db, game_id)
        if action == Action.PERIOD:
            live: Live | None = loaded_cog(self.bot, "Live")
            if live is None:
                return
            if row is None:
                await self.reply(message, PERIOD_ELSEWHERE)
            elif live.period_too_soon(message.channel.id) is None:  # paced: no public refusal
                await self.reply(message, await live.period_answer(row.game_id))
        elif action == Action.SCORE:
            live = loaded_cog(self.bot, "Live")
            if live is not None:
                answer = SCORE_ELSEWHERE if row is None else await live.score_answer(row.game_id)
                await self.reply_score(message, answer)
        elif action == Action.TV:
            schedule: Schedule | None = loaded_cog(self.bot, "Schedule")
            if schedule is not None:
                answer = TV_ELSEWHERE if row is None else await schedule.tv_answer(row)
                await self.reply(message, answer)
        elif action == Action.UPDATES:
            updates: GameUpdates | None = loaded_cog(self.bot, "GameUpdates")
            if updates is None:
                return
            if row is None:
                await self.reply(message, UPDATES_ELSEWHERE)
                return
            author = message.author
            text = await updates.toggle_at_once(row, author.id)
            await self.reply(message, text or await updates.start(row, author))

    async def reply_score(self, message: discord.Message, answer: str | ScoreAnswer) -> None:
        """!score: /score's image as a spoiler (Discord blurs a SPOILER_ file
        until each reader clicks it; its alt text names no score either), or,
        when it couldn't be drawn, its text inside spoiler bars (an embed can't
        be a spoiler). A text answer (not a game channel, the NHL down) as is."""
        if isinstance(answer, str):
            await self.reply(message, answer)
        elif answer.png is None:
            await self.reply(message, spoiler_text(answer.embed))
        else:
            image = io.BytesIO(answer.png)
            file = discord.File(image, filename=SCORE_FILENAME, spoiler=True, description=SCORE_ALT)
            await self.reply(message, None, file=file)

    async def leaderboard(self, message: discord.Message) -> None:
        game: Stocks | None = loaded_cog(self.bot, "Stocks")
        if game is None:
            return
        try:
            answer: str | discord.Embed = await game.leaderboard_embed()
        except httpx.HTTPError:
            answer = NHL_DOWN
        await self.reply(message, answer)

    async def send_by_dm(self, message: discord.Message, action: Action) -> None:
        """DM the member their /balance, /bets or /bet-history (public false)
        and say so in the channel, or there to use the command instead."""
        parlays: Parlays | None = loaded_cog(self.bot, "Parlays")
        if parlays is None:
            return
        author = message.author
        answer: str | discord.Embed | tuple[discord.Embed, discord.File]
        if action == Action.BALANCE:
            answer = await parlays.balance_answer(author, public=False)
        elif action == Action.OPEN_BETS:
            answer = await parlays.open_bets_embed(author, public=False)
        else:
            answer = await parlays.history_embed(author, 1, public=False)
        what, command = DM_WHAT[action]
        try:
            if isinstance(answer, str):
                await author.send(answer)
            elif isinstance(answer, tuple):  # /balance: with its chart
                await author.send(embed=answer[0], file=answer[1])
            else:
                await author.send(embed=answer)
        except discord.Forbidden:
            await self.reply(message, dms_closed_text(command))
            return
        except discord.HTTPException as exc:
            log.warning("%s by DM to %s failed: %s", command, author.id, exc)
            await self.reply(message, dm_failed_text(command))
            return
        await self.reply(message, dm_sent_text(what))

    async def reply(
        self,
        message: discord.Message,
        answer: str | discord.Embed | None,
        *,
        view: discord.ui.View | None = None,
        file: discord.File | None = None,
    ) -> None:
        """Reply to `message` (text, an embed, or None with just `file`),
        pinging no one; skipped if the message is gone (deleted, or removed by
        moderation, while the answer was built). What else Discord refuses is
        logged."""
        content, embed = (answer, None) if isinstance(answer, str) else (None, answer)
        reference = discord.MessageReference(
            message_id=message.id,
            channel_id=message.channel.id,
            guild_id=message.guild.id if message.guild is not None else None,
            fail_if_not_exists=True,
        )
        kwargs: dict[str, Any] = {"embed": embed} if embed is not None else {}
        if view is not None:
            kwargs["view"] = view
        if file is not None:
            kwargs["file"] = file
        try:
            await message.channel.send(
                content, allowed_mentions=NO_PINGS, reference=reference, **kwargs
            )
        except discord.HTTPException as exc:
            if exc.code == INVALID_FORM_BODY and "message_reference" in exc.text:
                log.debug("macro message %s is gone; reply skipped", message.id)
                return
            log.warning("macro reply in channel %s failed: %s", message.channel.id, exc)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Macros(bot))
