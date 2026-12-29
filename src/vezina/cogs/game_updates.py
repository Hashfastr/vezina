"""/updates: a game channel's live posts by DM.

In a game channel, /updates turns the member's DM updates for that game on or
off. On, the bot DMs them a copy of every new post the game channel gets
(goals, power plays, period starts and ends, the final), queued by
Live.mirror (cogs.live), and a short note when a posted goal is taken back
(Live.mark_overturned; other edits of posted messages aren't sent). They are
sent here in order, one at a time, off the Games lock, each subscriber's DM
channel opened once and kept (`dm_channels`, pruned after each final): Discord
limits how fast a bot may open DM channels. Turning them on first DMs a
confirmation, so a member whose DMs are closed is told at once instead of
subscribed.

Subscriptions (games.updates, migration 070) persist across restarts and end
after the final post is sent (or when the game is archived), or when the member
is exiled (cogs.exile). A member who can't be DMed any more (DMs closed, or
gone from the server) is dropped at the first refused DM, never retried. Caps:
games.updates.MAX_PER_GAME members per game, MAX_GAMES_PER_MEMBER games per
member, MAX_TOTAL across games, and at most QUEUE_MAX posts waiting (more are
dropped and logged). A final post is never dropped (at most one per game waits
beyond QUEUE_MAX): ending the game's subscriptions follows it. The queue is in
memory, so posts waiting when the bot stops aren't sent (the archive still
ends their subscriptions).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina.games import store
from vezina.games import updates as update_subs
from vezina.games.command_texts import UPDATES_ELSEWHERE
from vezina.games.lifecycle import State
from vezina.games.render import team_name
from vezina.games.store import GameRow
from vezina.services.cooldowns import per_member
from vezina.services.guild import main_guild

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
QUEUE_MAX = 100  # posts waiting to be DMed (each to every subscriber); finals aside
GAME_OVER = "This game is over: there are no more updates to send."
CANT_DM = (
    "I can't DM you. Allow direct messages from server members (this server's Privacy "
    "Settings), then run `/updates` again."
)
DM_FAILED = "Couldn't DM you right now; try again shortly."
FINAL_NOTE = "That's the final: your updates for this game are done."


def game_title(row: GameRow) -> str:
    return f"{team_name(row.away)} @ {team_name(row.home)}"


def started_dm(row: GameRow) -> str:
    return (
        f"You'll get the {game_title(row)} goals, power plays, periods and final here, "
        "until the game ends. Run `/updates` in the game channel again to stop them."
    )


def started_reply(row: GameRow) -> str:
    return (
        f"Updates for {game_title(row)} are on: check your DMs. "
        "Run `/updates` here again to stop them."
    )


def stopped_reply(row: GameRow) -> str:
    return f"Updates for {game_title(row)} stopped. Run `/updates` here again to restart them."


@dataclass(frozen=True)
class Mirrored:
    """One live post (or a note about one) to DM to a game's subscribers."""

    row: GameRow
    embed: discord.Embed | None
    final: bool  # the game's final post: its subscriptions end once it is sent
    note: str | None = None  # a line under the title, e.g. a goal taken back

    @property
    def content(self) -> str:
        where = f" · <#{self.row.text_channel_id}>" if self.row.text_channel_id else ""
        lines = [f"**{game_title(self.row)}**{where}"]
        if self.note:
            lines.append(self.note)
        if self.final:
            lines.append(FINAL_NOTE)
        return "\n".join(lines)


class GameUpdates(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        # bounded by `queue`: QUEUE_MAX posts, plus the finals, never dropped
        self.pending: asyncio.Queue[Mirrored] = asyncio.Queue()
        self.worker: asyncio.Task[None] | None = None
        # subscriber id -> their DM channel, opened once (discord.py keeps only
        # the latest 128 and reopening each time is rate-limited)
        self.dm_channels: dict[int, discord.DMChannel] = {}

    async def cog_load(self) -> None:
        self.worker = asyncio.create_task(self.deliver_loop())

    async def cog_unload(self) -> None:
        if self.worker is not None:
            self.worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.worker

    def queue(self, row: GameRow, embed: discord.Embed, *, final: bool) -> None:
        """Queue a live post for the game's subscribers (Live.mirror, under the
        Games lock: never waits). A final is always queued: its subscriptions
        end once it is sent."""
        self.put(Mirrored(row, embed, final))

    def queue_note(self, row: GameRow, note: str) -> None:
        """Queue a note about a posted event (a goal taken back) for the game's
        subscribers (Live.mark_overturned; never waits)."""
        self.put(Mirrored(row, None, final=False, note=note))

    def put(self, item: Mirrored) -> None:
        if not item.final and self.pending.qsize() >= QUEUE_MAX:
            log.warning("DM updates queue full; game %s post not DMed", item.row.game_id)
            return
        self.pending.put_nowait(item)

    async def deliver_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            item = await self.pending.get()
            try:
                await self.deliver(item)
            except Exception:
                log.exception("DM updates of game %s failed", item.row.game_id)

    async def deliver(self, item: Mirrored) -> None:
        """DM the post to every subscriber of its game; after the final post,
        end the game's subscriptions (also if sending failed part way)."""
        db, game_id = self.bot.db, item.row.game_id
        try:
            guild = main_guild(self.bot)
            users = await update_subs.subscribers(db, game_id)
            sent = 0
            for user_id in users:
                if await self.send(guild, user_id, item):
                    sent += 1
            if users:  # one line per post, not one per DM
                log.info("game %s post DMed to %d of %d subscribers", game_id, sent, len(users))
        finally:
            if item.final:
                await update_subs.end(db, game_id)
                still = await update_subs.all_subscribers(db)
                self.dm_channels = {u: c for u, c in self.dm_channels.items() if u in still}

    async def send(self, guild: Any, user_id: int, item: Mirrored) -> bool:
        """DM one subscriber; one who left the server or whose DMs are closed is
        dropped, other failures only log (the next post tries again). Whether
        it was sent."""
        game_id = item.row.game_id
        member = guild.get_member(user_id) if guild is not None else None
        if member is None:
            if guild is not None and guild.chunked:  # not just a member cache still loading
                await update_subs.unsubscribe(self.bot.db, game_id, user_id)
            return False
        try:
            dm = self.dm_channels.get(user_id)
            if dm is None:
                dm = self.dm_channels[user_id] = await member.create_dm()
            if item.embed is None:
                await dm.send(item.content)
            else:
                await dm.send(item.content, embed=item.embed)
        except discord.Forbidden:
            log.info("DMs of %s are closed; game %s updates stopped", user_id, game_id)
            self.dm_channels.pop(user_id, None)
            await update_subs.unsubscribe(self.bot.db, game_id, user_id)
            return False
        except discord.HTTPException as exc:
            log.warning("DM update of game %s to %s failed: %s", game_id, user_id, exc)
            return False
        return True

    @app_commands.command(
        name="updates",
        description="DM me this game's goals, power plays, periods and final (in a game channel)",
    )
    @app_commands.guild_only()
    @per_member()
    async def updates_command(self, interaction: discord.Interaction) -> None:
        db = self.bot.db
        channel_id = interaction.channel_id
        game_id = None if channel_id is None else await store.game_for_channel(db, channel_id)
        row = None if game_id is None else await store.get(db, game_id)
        if row is None:
            await interaction.response.send_message(UPDATES_ELSEWHERE, ephemeral=True)
            return
        if (text := await self.toggle_at_once(row, interaction.user.id)) is not None:
            await interaction.response.send_message(text, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(await self.start(row, interaction.user), ephemeral=True)

    async def toggle_at_once(self, row: GameRow, user_id: int) -> str | None:
        """/updates' answers that need no DM (the !scoreupdates macro's too):
        stopped (they were on), the game is over, or a cap is reached; None:
        `start` them."""
        db = self.bot.db
        if await update_subs.unsubscribe(db, row.game_id, user_id):
            return stopped_reply(row)
        if row.state not in (State.OPEN, State.LIVE):
            return GAME_OVER
        return update_subs.cap_refusal(
            await update_subs.game_members(db, row.game_id),
            await update_subs.member_games(db, user_id),
            await update_subs.total(db),
        )

    async def start(self, row: GameRow, user: discord.User | discord.Member) -> str:
        """Turn `user`'s updates for the game on once the confirmation DM went
        out; the answer to give them."""
        try:
            await user.send(started_dm(row))
        except discord.Forbidden:
            return CANT_DM
        except discord.HTTPException as exc:
            log.warning("/updates confirmation DM to %s failed: %s", user.id, exc)
            return DM_FAILED
        await update_subs.subscribe(self.bot.db, row.game_id, user.id)
        return started_reply(row)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(GameUpdates(bot))
