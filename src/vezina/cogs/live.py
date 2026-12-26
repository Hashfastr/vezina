"""Live game events: post goals, power plays, period ends and the result.

Registers `handle` on the Games cog's `live_handlers` (in cog_load if Games is
already loaded, else on_ready; registration is idempotent). Each live tick it
posts the events since `games.last_sort_order` through the game's webhook, with
the team's approved GIF (team_gifs), else the built-in default (events.DEFAULT_GIFS,
uploaded as an attachment); period-end posts carry no GIF (see events.GIF_EVENT_KEYS).

Goal and power-play messages are remembered by content fingerprint
(games.live_posts; see games.events). When the NHL later adds assists, fills
in a penalty's infraction or republishes a play under a new eventId/sortOrder,
the existing message is edited, never reposted; a power play cancelled by a
late coincidental penalty is edited to "No power play", as is one whose
penalty leaves the feed (rescinded); posts follow their play when its fingerprint
changes (see events.rekey). While the feed holds a play twice (an old copy and
its republish), the last copy published is the one shown (events.tracked), so
the message isn't edited back and forth (with its GIF re-uploaded) every poll.

`last_sort_order` is saved after every successful post, so a crash or failed
post re-posts at most one event and never skips one. It never passes a play the
NHL published malformed (PlayByPlay.skipped, see events.plan) for
SKIPPED_HOLD_POLLS polls, so the play is posted once a republish parses; later
events post meanwhile and are edited, not reposted, when planned again. A play
still malformed after that is given up on and the cursor moves past it (the
poll count is in memory: a restart holds it for another SKIPPED_HOLD_POLLS).
While such a play is held, posted goals and power plays missing from the feed
aren't counted toward OVERTURN_POLLS: the missing one may be the malformed play.

Runs under the Games lock: never call back into the Games cog from here, except
Games.replace_webhook (it doesn't take the lock), used when the game's webhook
was deleted mid-game.

Each live tick also keeps a rough period / time left in the game voice
channel's status (games.vc_status), at most once a minute.
After the 1st and 2nd periods, `intermission_loop` counts 15 minutes down in
the game voice channel's status, once a minute (games.intermission).
Text channels have no status, so the same loop also puts the period (no time
left) in the game text channel topic (games.topic; at most every 5 min, the
most Discord's topic rate limit allows). Topic edits happen outside the Games
lock so a rate-limit wait never stalls live posts.

After a game is final, `summary_loop` posts one post-game summary (three stars
+ goalies) once the NHL publishes the stars; see games.postgame.should_post.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from vezina.db import Database
from vezina.games import intermission, live_posts, store, topic, vc_status
from vezina.games.events import (
    GIF_EVENT_KEYS,
    Goal,
    Once,
    PeriodEnd,
    PeriodStart,
    Plan,
    PowerPlay,
    Tracked,
    latest_gif,
    offsetting,
    plan,
    rebase,
    rekey,
    tracked,
)
from vezina.games.lifecycle import State
from vezina.games.live_posts import LivePost
from vezina.games.live_render import (
    catch_up_embed,
    event_embed,
    offsetting_embed,
    overturned_embed,
    rescinded_embed,
    status_embed,
)
from vezina.games.postgame import postgame_embed, should_post
from vezina.games.store import GameRow
from vezina.nhl.models import PlayByPlay, parse_goalies, parse_three_stars
from vezina.services import emojis
from vezina.services.cooldowns import per_member
from vezina.services.gifs import default_for, media
from vezina.services.guild import main_guild
from vezina.services.loops import survive
from vezina.services.webhooks import edit_webhook_message, send_webhook

if TYPE_CHECKING:
    from vezina.bot import Vezina
    from vezina.cogs.games import Games

log = logging.getLogger(__name__)
OFFSETTING = "offsetting"  # live_posts.signature of a power play turned into "No power play"
OVERTURNED = "overturned"  # live_posts.signature of a goal turned into "No goal"
RESCINDED = "rescinded"  # live_posts.signature of a power play whose penalty left the feed
# Polls (5 s apart) a posted goal / power play must be missing from the feed before
# it counts as overturned / rescinded; the NHL briefly drops plays while republishing.
OVERTURN_POLLS = 3
# Polls a play skipped as malformed holds the live cursor below it (~5 min at the
# default 5 s live poll), waiting for the NHL to republish it fixed; events after
# it post in the meantime, so a play that stays malformed delays nothing.
SKIPPED_HOLD_POLLS = 60
monotonic = time.monotonic  # module attribute so tests can fake elapsed time


async def siren_step(bot: Any, guild: Any) -> str | None:
    """Upload the animated siren emoji (also run on start); failures only log."""
    try:
        created = await emojis.ensure_siren(guild)
    except discord.HTTPException:
        log.exception("uploading the siren emoji failed")
        return "Siren emoji upload failed (see logs)."
    return "Siren emoji created." if created else None


# seconds a status / topic edit may take: discord.py sleeps through a 429 inside
# the call, and these run under the Games lock or share a loop with other games
EDIT_TIMEOUT = 10.0
PERIOD_COOLDOWN = 10.0  # seconds between /period uses per channel
SYNC_SLACK = timedelta(minutes=1)  # countdown drift tolerated before re-syncing


topic_key = store.topic_key  # kv key of a game's last topic (format lives in store)


async def load_topic(db: Database, game_id: int) -> tuple[str | None, datetime | None]:
    """The last topic set for a game and when, persisted so Discord's channel-edit
    limit (2 per 10 minutes) holds across restarts too."""
    raw = await db.kv_get(topic_key(game_id))
    if not raw:
        return None, None
    try:
        data = json.loads(raw)
        return data["text"], datetime.fromisoformat(data["at"])
    except (ValueError, KeyError, TypeError):  # a corrupt value: as if never set
        return None, None


async def save_topic(db: Database, game_id: int, text: str, at: datetime) -> None:
    await db.kv_set(topic_key(game_id), json.dumps({"text": text, "at": at.isoformat()}))


class Live(commands.Cog):
    setup_steps = ((5, siren_step),)  # run by /setup, see cogs.setup.collect_steps

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        # game_id -> (status text, when set); in memory, a restart just re-sets it
        self.vc_statuses: dict[int, tuple[str | None, datetime]] = {}
        self.clock_texts: dict[int, str | None] = {}  # game_id -> rough clock, from live ticks
        # game_id -> (topic, when set)
        self.topics: dict[int, tuple[str | None, datetime | None]] = {}
        # (game, goal or power-play fp) -> polls absent
        self.missing_goals: dict[tuple[int, str], int] = {}
        # game_id -> `through` of a catch-up whose posting failed part way; in memory
        # (a restart mid-retry may post one more summary), dropped once it completes
        self.catching_up: dict[int, int] = {}
        # (game, sort order of a play skipped as malformed) -> polls seen skipped
        self.skipped_polls: dict[tuple[int, int], int] = {}
        self.period_used: dict[int, float] = {}  # channel id -> last /period (monotonic)

    async def cog_load(self) -> None:
        self.register()
        self.summary_loop.start()
        self.intermission_loop.start()

    async def cog_unload(self) -> None:
        self.summary_loop.cancel()
        self.intermission_loop.cancel()
        games = self.games()
        if games is not None and self.handle in games.live_handlers:
            games.live_handlers.remove(self.handle)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        self.register()
        guild = main_guild(self.bot)
        if guild is not None:
            await siren_step(self.bot, guild)

    def games(self) -> Games | None:
        """The Games cog, if loaded (get_cog is untyped: it returns a plain Cog)."""
        return cast("Games | None", self.bot.get_cog("Games"))

    def siren(self) -> str:
        return emojis.siren(main_guild(self.bot))

    @tasks.loop(minutes=1)
    @survive
    async def summary_loop(self) -> None:
        for game_id in await store.summary_pending(self.bot.db):
            try:
                await self.post_summary(game_id)
            except Exception:
                log.exception("post-game summary for %s failed", game_id)

    @tasks.loop(minutes=1)
    @survive
    async def intermission_loop(self) -> None:
        await self.tick_intermissions()
        await self.tick_topics()

    @summary_loop.before_loop
    @intermission_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def tick_intermissions(self, now: datetime | None = None) -> None:
        """Refresh every running countdown; clear finished ones."""
        now = now or discord.utils.utcnow()
        for countdown in await intermission.active(self.bot.db):
            await self.tick_one(countdown, now)

    async def tick_topics(self, now: datetime | None = None) -> None:
        """Mirror the game status into each live game's text channel topic."""
        now = now or discord.utils.utcnow()
        started = monotonic()
        countdowns = {c.game_id: c for c in await intermission.active(self.bot.db)}
        for game_id, clock in list(self.clock_texts.items()):
            try:
                await self.topic_one(game_id, clock, countdowns.get(game_id), now, started)
            except Exception:  # one game's failure must not stop the others' topics
                log.exception("game topic for %s failed", game_id)

    async def topic_one(
        self,
        game_id: int,
        clock: str | None,
        countdown: intermission.Countdown | None,
        now: datetime,
        started: float,
    ) -> None:
        row = await store.get(self.bot.db, game_id)
        if row is None or row.state == State.ARCHIVED or row.text_channel_id is None:
            self.forget(game_id)
            await self.bot.db.kv_delete(topic_key(game_id))
            return
        text = topic.topic(row.away, row.home, topic.status(clock, countdown, now))
        if game_id not in self.topics:  # after a restart: the last edit is in the DB
            self.topics[game_id] = await load_topic(self.bot.db, game_id)
        last_text, last_at = self.topics[game_id]
        if not topic.should_update(text, last_text, last_at, now):
            return
        channel = self.bot.get_channel(row.text_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        # bounded: a rate-limit sleep inside edit must not stall the
        # intermission countdowns that share this loop
        await asyncio.wait_for(channel.edit(topic=text, reason="Game clock"), EDIT_TIMEOUT)
        # when the edit finished, not when the tick began: earlier edits or a
        # rate-limit wait inside this one would otherwise shorten the next gap
        at = now + timedelta(seconds=monotonic() - started)
        self.topics[game_id] = (text, at)
        await save_topic(self.bot.db, game_id, text, at)

    def forget(self, game_id: int) -> None:
        """Drop the in-memory state of a game that is over (archived or gone)."""
        self.clock_texts.pop(game_id, None)
        self.topics.pop(game_id, None)
        self.vc_statuses.pop(game_id, None)
        self.catching_up.pop(game_id, None)
        self.missing_goals = {k: v for k, v in self.missing_goals.items() if k[0] != game_id}
        self.skipped_polls = {k: v for k, v in self.skipped_polls.items() if k[0] != game_id}

    async def tick_one(self, countdown: intermission.Countdown, now: datetime) -> None:
        """show_intermission, logging failures (the next minute retries)."""
        try:
            await self.show_intermission(countdown, now)
        except Exception:
            log.exception("intermission status for game %s failed", countdown.game_id)

    async def show_intermission(self, countdown: intermission.Countdown, now: datetime) -> None:
        text = intermission.status_text(countdown.period, countdown.ends, now)
        channel = (
            self.bot.get_channel(countdown.voice_channel_id) if countdown.voice_channel_id else None
        )
        if not isinstance(channel, discord.VoiceChannel):
            channel = None
        if channel is not None:
            try:
                # bounded: this runs under the Games lock when a period end is posted
                await asyncio.wait_for(
                    channel.edit(status=text, reason="Intermission countdown"), EDIT_TIMEOUT
                )
            except discord.NotFound:
                channel = None
            except Exception:
                if text is not None:
                    raise  # the next minute retries
                # the countdown is over either way; the clock status takes over
                log.exception("clearing the intermission status of %s failed", countdown.game_id)
        if text is None or channel is None:
            await intermission.clear(self.bot.db, countdown.game_id)
            self.vc_statuses.pop(countdown.game_id, None)  # clock status takes over

    async def post_summary(self, game_id: int, now: datetime | None = None) -> bool:
        """Post the summary if it's time; True when posted (or given up on)."""
        row = await store.get(self.bot.db, game_id)
        if row is None or row.final_at is None:
            return False
        try:
            stars = parse_three_stars(await self.bot.nhl.landing(game_id))
            archive_after = timedelta(minutes=self.bot.config.games.archive_after_minutes)
            if not should_post(
                bool(stars), row.final_at, now or discord.utils.utcnow(), archive_after
            ):
                return False
            goalies = parse_goalies(await self.bot.nhl.boxscore(game_id))
        except httpx.HTTPError as exc:
            log.warning("post-game data for %s unavailable: %s", game_id, exc)
            return False
        games = self.games()
        if games is None:
            return False
        async with games.lock:  # don't race the archive step deleting the webhook
            row = await store.get(self.bot.db, game_id)
            if row is None or row.state != State.FINAL or not row.webhook_url:
                return False
            try:
                embed = postgame_embed(row.away, row.home, stars, goalies)
                await send_webhook(self.bot, row.webhook_url, embed=embed)
            except discord.NotFound:
                log.warning("webhook for game %s is gone; skipping summary", game_id)
            await store.mark_summary_posted(self.bot.db, game_id)
        return True

    @app_commands.command(name="period", description="Current period, clock and score of this game")
    @app_commands.guild_only()
    @per_member()
    async def period(self, interaction: discord.Interaction) -> None:
        channel_id = interaction.channel_id
        game_id = (
            None if channel_id is None else await store.game_for_channel(self.bot.db, channel_id)
        )
        if channel_id is None or game_id is None:
            await interaction.response.send_message("Run this in a game channel.", ephemeral=True)
            return
        now = monotonic()
        # expired cooldowns are dropped, so channels long gone don't pile up
        self.period_used = {c: t for c, t in self.period_used.items() if now - t < PERIOD_COOLDOWN}
        wait = PERIOD_COOLDOWN - (now - self.period_used.get(channel_id, -math.inf))
        if wait > 0:
            await interaction.response.send_message(
                f"Someone just asked; try again in {math.ceil(wait)} s.", ephemeral=True
            )
            return
        self.period_used[channel_id] = now
        await interaction.response.defer(ephemeral=True)
        try:
            embed = status_embed(await self.bot.nhl.play_by_play(game_id))
        except httpx.HTTPError as exc:
            log.warning("period lookup for %s failed: %s", game_id, exc)
            await interaction.followup.send("Couldn't reach the NHL API, try again shortly.")
            return
        except Exception:  # unexpected feed shape: still answer the deferred interaction
            log.exception("period lookup for %s failed", game_id)
            await interaction.followup.send("Couldn't read the NHL game data, sorry.")
            return
        await interaction.followup.send(embed=embed)

    def register(self) -> bool:
        """Add `handle` to the Games cog once; False if Games is not loaded yet."""
        games = self.games()
        if games is None:
            return False
        if self.handle not in games.live_handlers:
            games.live_handlers.append(self.handle)
        return True

    async def handle(self, row: GameRow, pbp: PlayByPlay) -> None:
        if not row.webhook_url:
            return
        current = tracked(pbp)
        await self.reconcile(row, pbp, current)
        posted = await live_posts.load(self.bot.db, row.game_id)
        start = rebase(pbp, row.last_sort_order, posted.keys())
        if start < row.last_sort_order:
            log.warning(
                "game %s: feed renumbered below cursor %s; replanning from %s",
                row.game_id,
                row.last_sort_order,
                start,
            )
            await store.rewind_sort_order(self.bot.db, row.game_id, start)
            row = replace(row, last_sort_order=start)
            self.catching_up.pop(row.game_id, None)
        resume = self.catching_up.get(row.game_id)
        hold = self.held(row, pbp)
        todo = plan(pbp, row.last_sort_order, posted.keys(), resume, hold)
        for event in todo.events:
            if isinstance(event, Goal) and event.sort_order <= row.last_sort_order:
                log.warning(
                    "game %s: goal %s (sortOrder %s) appeared below cursor %s; posting it late",
                    row.game_id,
                    event.fingerprint,
                    event.sort_order,
                    row.last_sort_order,
                )
        # recovered events (events.missed) can come with no new plays at all
        if todo.through > row.last_sort_order or todo.events or todo.catch_up:
            await self.post(row, todo)
        await self.refresh_posts(row, pbp, current)
        await self.sync_intermission(row, pbp)
        await self.update_clock_status(row, pbp)
        self.clock_texts[row.game_id] = topic.clock_text(pbp)  # applied by tick_topics

    def held(self, row: GameRow, pbp: PlayByPlay) -> set[int]:
        """Sort orders of the feed's malformed plays the cursor still waits below:
        those seen skipped for at most SKIPPED_HOLD_POLLS polls (counts of plays
        that parse again, or left the feed, are dropped)."""
        game = row.game_id
        counts = {s: self.skipped_polls.get((game, s), 0) + 1 for s in pbp.skipped}
        self.skipped_polls = {k: v for k, v in self.skipped_polls.items() if k[0] != game}
        self.skipped_polls.update({(game, s): n for s, n in counts.items()})
        for s, n in counts.items():
            if n == SKIPPED_HOLD_POLLS + 1 and s > row.last_sort_order:
                log.warning("game %s: play %s still malformed; moving the cursor past it", game, s)
        return {s for s, n in counts.items() if n <= SKIPPED_HOLD_POLLS}

    def awaiting_republish(self, game_id: int, pbp: PlayByPlay) -> bool:
        """Whether the feed has a malformed play still within its SKIPPED_HOLD_POLLS
        (read only: `held` counts the polls; a play it hasn't counted yet waits)."""
        return any(
            self.skipped_polls.get((game_id, s), 0) <= SKIPPED_HOLD_POLLS for s in pbp.skipped
        )

    async def reconcile(self, row: GameRow, pbp: PlayByPlay, current: list[Tracked]) -> None:
        """Move posts whose event got a new fingerprint (a goal renumbered after an
        earlier one was overturned, a corrected penalty time; see events.rekey) and
        mark the goals they displace overturned, before anything is posted or edited."""
        posted = await live_posts.load(self.bot.db, row.game_id)
        active = {k: p.signature for k, p in posted.items() if "#" not in k}
        change = rekey(pbp, current, active)
        if not change.moves:
            return
        for key in change.displaced:
            try:
                await self.mark_overturned(row, key, posted[key])
            except Exception:  # its key isn't free: retry the whole move next poll
                log.exception("marking %s of game %s overturned failed", key, row.game_id)
                return
        await live_posts.move(self.bot.db, row.game_id, change.moves)
        events = {e.fingerprint: e for e in current}
        for old, new in change.moves.items():
            self.missing_goals.pop((row.game_id, old), None)
            # the signature has no score: re-render even when it is unchanged
            edit = self.edit_post(row, events[new], posted[old], force=True)
            await self.safely(edit, row, new)

    async def sync_intermission(self, row: GameRow, pbp: PlayByPlay) -> None:
        """Move a running countdown's end to the NHL's intermission clock: the
        countdown starts at a fixed LENGTH when the period end is posted, which
        runs late after a slow poll or a restart, and real intermissions vary."""
        now = discord.utils.utcnow()
        ends = intermission.ends_from_clock(pbp, now)
        if ends is None:
            return
        mine = [c for c in await intermission.active(self.bot.db) if c.game_id == row.game_id]
        for countdown in mine:
            if abs(countdown.ends - ends) > SYNC_SLACK:
                await intermission.start(self.bot.db, row.game_id, countdown.period, ends)
        if not mine and pbp.clock is not None and ends - now > SYNC_SLACK:
            # the period end was never posted (or the countdown was lost): the
            # NHL says it's intermission, so count down from its clock anyway
            await intermission.start(self.bot.db, row.game_id, pbp.clock.period, ends)

    async def update_clock_status(
        self, row: GameRow, pbp: PlayByPlay, now: datetime | None = None
    ) -> None:
        """Rough period/time left in the voice channel status; failures only log."""
        now = now or discord.utils.utcnow()
        if row.voice_channel_id is None:
            return
        if any(c.game_id == row.game_id for c in await intermission.active(self.bot.db)):
            return  # the intermission countdown owns the status
        text = vc_status.clock_status(pbp)
        last_text, last_at = self.vc_statuses.get(row.game_id, (None, None))
        if not vc_status.should_update(text, last_text, last_at, now):
            return
        channel = self.bot.get_channel(row.voice_channel_id)
        if not isinstance(channel, discord.VoiceChannel):
            return
        try:
            # bounded: this runs under the Games lock, so a rate-limit sleep inside
            # edit would hold every game's live posts
            await asyncio.wait_for(channel.edit(status=text, reason="Game clock"), EDIT_TIMEOUT)
        except Exception:
            log.exception("game clock status for %s failed", row.game_id)
            # retry once MIN_INTERVAL has passed, not on every 5 s poll
            self.vc_statuses[row.game_id] = (last_text, now)
            return
        self.vc_statuses[row.game_id] = (text, now)

    async def post(self, row: GameRow, todo: Plan) -> None:
        """Post the plan in order; stop (without advancing) at the first failure."""
        db, url = self.bot.db, row.webhook_url
        if not url:  # handle() checks; keeps the type narrow
            return
        posted = await live_posts.load(db, row.game_id)
        try:
            if todo.catch_up is not None:
                await send_webhook(self.bot, url, embed=catch_up_embed(todo.catch_up))
                # a retry after a failure below (or a re-plan from a cursor held
                # below a malformed play) finishes this catch-up, not a new one
                self.catching_up[row.game_id] = todo.planned
            for event in todo.events:
                track = isinstance(event, Goal | PowerPlay)
                once = isinstance(event, Once)
                # never past a play held as malformed (todo.through stops below it)
                reached = min(event.sort_order, todo.through)
                if once and event.fingerprint in posted:  # republished: already announced
                    await store.save_sort_order(db, row.game_id, reached)
                    continue
                if track and event.fingerprint in posted:  # republished play: edit, don't repost
                    # kept current: a later copy in this plan compares with this one
                    posted[event.fingerprint] = await self.edit_post(
                        row, event, posted[event.fingerprint]
                    )
                else:
                    gif = None
                    if event.key in GIF_EVENT_KEYS:
                        gif = await latest_gif(db, event.team, event.key)
                    image, file = media(gif, default_for(event.key))
                    msg = await send_webhook(
                        self.bot,
                        url,
                        embed=event_embed(event, image, self.siren()),
                        file=file,
                        wait=True,  # every event is a Tracked or Once: remember its message
                    )
                    if msg is not None:
                        signature = event.signature if track else event.fingerprint
                        post = LivePost(msg.id, signature, gif)
                        posted[event.fingerprint] = post
                        await live_posts.save(db, row.game_id, event.fingerprint, post)
                await store.save_sort_order(db, row.game_id, reached)
                if isinstance(event, PeriodStart):  # play resumed: countdown is over
                    await intermission.clear(db, row.game_id)
                    self.vc_statuses.pop(row.game_id, None)
                if isinstance(event, PeriodEnd) and intermission.starts_intermission(event):
                    ends = discord.utils.utcnow() + intermission.LENGTH
                    await intermission.start(db, row.game_id, event.period, ends)
                    countdown = intermission.Countdown(
                        row.game_id, row.voice_channel_id, event.period, ends
                    )
                    await self.tick_one(countdown, discord.utils.utcnow())
        except discord.NotFound:
            # the webhook was deleted: the failed event wasn't sent, so the next
            # poll posts it (once) through a new webhook
            log.warning("webhook of game %s is gone; replacing it", row.game_id)
            await self.replace_webhook(row)
            return
        except Exception:
            log.exception("posting live events for game %s failed", row.game_id)
            return
        await store.save_sort_order(db, row.game_id, todo.through)
        # any interrupted catch-up is done, unless the cursor is held below its end
        if self.catching_up.get(row.game_id, todo.through) <= todo.through:
            self.catching_up.pop(row.game_id, None)

    async def replace_webhook(self, row: GameRow) -> None:
        """Have Games make the game a new webhook (Games.replace_webhook, which
        doesn't take the lock we run under); failures only log, the next poll's
        post retries."""
        games = self.games()
        if games is None:
            return
        try:
            await games.replace_webhook(row)
        except Exception:
            log.exception("replacing the webhook of game %s failed", row.game_id)

    async def refresh_posts(
        self, row: GameRow, pbp: PlayByPlay, current: list[Tracked] | None = None
    ) -> None:
        """Edit posted goal / power-play messages whose details changed in the feed,
        mark power plays a later coincidental penalty cancelled, and goals / power
        plays gone from the feed overturned / rescinded. `current` is tracked(pbp).

        While the feed has a play the parser skipped as malformed and the cursor
        still waits for it (see held), a missing post may be that very play: its
        missing count is frozen, so a goal the NHL briefly republishes malformed
        isn't marked "No goal" and then posted again once it parses."""
        current = tracked(pbp) if current is None else current
        saved = await store.get(self.bot.db, row.game_id)
        through = saved.last_sort_order if saved else row.last_sort_order
        posted = await live_posts.load(self.bot.db, row.game_id)
        for event in current:
            if event.sort_order > through:
                continue
            post = posted.get(event.fingerprint)
            if post is not None and post.signature != event.signature:
                await self.safely(self.edit_post(row, event, post), row, event.fingerprint)
        # the whole feed, not just up to the cursor: while posting is stuck behind a
        # failing event, a play republished past the cursor must not look gone
        now = {e.fingerprint for e in current}
        waiting = self.awaiting_republish(row.game_id, pbp)
        for fingerprint, post in posted.items():
            if post.signature != OFFSETTING and offsetting(pbp, fingerprint, now):
                await self.safely(self.mark_offsetting(row, fingerprint, post), row, fingerprint)
        for fingerprint, post in posted.items():
            key = (row.game_id, fingerprint)
            if "#" in fingerprint or not fingerprint.startswith(("goal:", "pp:")):
                continue  # an already retired post, or a once-only one
            is_pp = fingerprint.startswith("pp:")
            if fingerprint in now or (is_pp and offsetting(pbp, fingerprint, now)):
                self.missing_goals.pop(key, None)
                continue
            if waiting:
                continue  # may be the malformed play: neither gone nor back yet
            self.missing_goals[key] = self.missing_goals.get(key, 0) + 1
            if self.missing_goals[key] >= OVERTURN_POLLS:
                self.missing_goals.pop(key)
                mark = self.mark_rescinded if is_pp else self.mark_overturned
                await self.safely(mark(row, fingerprint, post), row, fingerprint)

    async def safely(self, edit: Any, row: GameRow, fingerprint: str) -> None:
        try:
            await edit
        except Exception:
            log.exception("editing %s of game %s failed", fingerprint, row.game_id)

    async def edit_post(
        self, row: GameRow, event: Tracked, post: LivePost, force: bool = False
    ) -> LivePost:
        """Edit the event's message if it changed (or `force`); returns the post as
        now stored. If the message was deleted the edit is skipped (see replace) and
        the new signature recorded, so it isn't retried."""
        if post.signature == event.signature and not force:
            return post
        image, file = media(post.gif_url, default_for(event.key))
        await self.replace(row, post, event_embed(event, image, self.siren()), file)
        updated = LivePost(post.message_id, event.signature, post.gif_url)
        await live_posts.save(self.bot.db, row.game_id, event.fingerprint, updated)
        return updated

    async def mark_overturned(self, row: GameRow, fingerprint: str, post: LivePost) -> None:
        """The goal left the feed: say so on its post and free its fingerprint, so a
        later goal producing the same score (e.g. 1-0 again) is posted, not edited in."""
        scorer = post.signature.split("|", 1)[0] or None
        await self.replace(row, post, overturned_embed(fingerprint, scorer), None, drop_files=True)
        retired = LivePost(post.message_id, OVERTURNED, None)
        await live_posts.retire(self.bot.db, row.game_id, fingerprint, retired)

    async def mark_rescinded(self, row: GameRow, fingerprint: str, post: LivePost) -> None:
        """The penalty left the feed: say so and free the fingerprint (see mark_overturned)."""
        await self.replace(row, post, rescinded_embed(fingerprint), None, drop_files=True)
        retired = LivePost(post.message_id, RESCINDED, None)
        await live_posts.retire(self.bot.db, row.game_id, fingerprint, retired)

    async def mark_offsetting(self, row: GameRow, fingerprint: str, post: LivePost) -> None:
        await self.replace(row, post, offsetting_embed(fingerprint), None, drop_files=True)
        updated = LivePost(post.message_id, OFFSETTING, None)
        await live_posts.save(self.bot.db, row.game_id, fingerprint, updated)

    async def replace(
        self, row: GameRow, post: LivePost, embed: discord.Embed, file: Any, drop_files=False
    ) -> None:
        if not row.webhook_url:  # handle() checks first
            return
        try:
            await edit_webhook_message(
                self.bot,
                row.webhook_url,
                post.message_id,
                embed=embed,
                file=file,
                drop_files=drop_files,
            )
        except discord.NotFound:
            log.warning("live message %s of game %s is gone", post.message_id, row.game_id)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Live(bot))
