"""Live game events: post goals, power plays, period ends and the result.

The Games cog calls `handle` each live tick. It posts the events since
`games.last_sort_order` through the game's webhook, with the team's approved
GIF (teamgifs.store.event_gif), else the built-in default (events.DEFAULT_GIFS,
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

Each live tick notes the game's period (games.topic.clock_text) and
`topic_loop`, every minute, puts it in the game text channel topic
(games.topic; changed at most every 5 min, the most Discord's topic rate
limit allows). Topic edits happen outside the Games lock so a rate-limit wait never
stalls live posts.

After a game is final, `summary_loop` posts one game summary, the end-of-game
card (games.final_card: stars with photos, goalies, leaders, the boxscore, the
underdog line from the closing odds), once the NHL has published all it shows;
never an incomplete one, and nothing past [games] summary_max_wait_minutes.

A period-end post is edited, in the background, to carry the end-of-period card
(games.period_card: the period's goals, lines and pairs by time on ice) once
the NHL's shift charts cover the period, see PERIOD_CARD_RETRY; an incomplete
card is never shown. The end of the period that ends the game isn't posted:
the game summary takes its place.

Every new event post is also queued as a DM to the game's /updates
subscribers (`mirror`, cogs.game_updates), and so is a short note when a goal
is taken back (`mark_overturned`); other edits to posted messages aren't.

/period: the clock and score; /score: the same plus every goal so far, drawn
as an image (games.score_image; its text embed if drawing fails). The last
image drawn for each game is kept with what it shows, so a burst of /score and
!score at a goal draws it once.
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import time
from collections.abc import Awaitable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from vezina.games import card_posts, live_posts, store, topic
from vezina.games.command_texts import PERIOD_ELSEWHERE, SCORE_ELSEWHERE
from vezina.games.events import (
    GameEnd,
    GameEvent,
    Goal,
    Once,
    PeriodEnd,
    Plan,
    PowerPlay,
    Tracked,
    offsetting,
    plan,
    rebase,
    rekey,
    tracked,
)
from vezina.games.lifecycle import State
from vezina.games.live_posts import LivePost
from vezina.games.live_render import (
    ScoreAnswer,
    catch_up_embed,
    event_embed,
    offsetting_embed,
    overturned_embed,
    overturned_note,
    period_end_image_embed,
    rescinded_embed,
    score_embed,
    status_embed,
)
from vezina.games.score_image import FILENAME as SCORE_FILENAME
from vezina.games.score_image import ScoreCard, alt_text, score_card
from vezina.games.score_image import render as render_score
from vezina.games.store import GameRow
from vezina.nhl.models import PlayByPlay, parse_goalies, parse_three_stars
from vezina.services import emojis
from vezina.services.cogs import loaded_cog
from vezina.services.cooldowns import per_member
from vezina.services.emojis import IMAGE_LOGO_DIR as LOGO_DIR
from vezina.services.gifs import default_for, is_url, media
from vezina.services.guild import main_guild
from vezina.services.loops import survive
from vezina.services.text import NHL_DOWN
from vezina.services.webhooks import edit_webhook_message, send_webhook
from vezina.teamgifs.store import event_gif

if TYPE_CHECKING:
    from vezina.bot import Vezina
    from vezina.cogs.game_updates import GameUpdates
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
sleep = asyncio.sleep  # ...and the waits between end-of-period card redraws
# The end-of-period card (games.period_card) is edited into the "End of 2nd" post
# once complete; the NHL's shift charts lag, so it is tried every
# PERIOD_CARD_RETRY seconds until they cover the whole period (or
# PERIOD_CARD_WINDOW passes: the intermission is ~18 min; the post keeps its text).
PERIOD_CARD_RETRY = 60.0
PERIOD_CARD_WINDOW = 15 * 60.0


async def siren_step(bot: Any, guild: Any) -> str | None:
    """Upload the animated siren emoji (also run on start); failures only log."""
    try:
        created = await emojis.ensure_siren(guild)
    except discord.HTTPException:
        log.exception("uploading the siren emoji failed")
        return "Siren emoji upload failed (see logs)."
    return "Siren emoji created." if created else None


# seconds a topic edit may take: discord.py sleeps through a 429 inside the
# call, and the topics of every game share one loop
EDIT_TIMEOUT = 10.0
PERIOD_COOLDOWN = 10.0  # seconds between /period uses per channel
NHL_UNREADABLE = "Couldn't read the NHL game data, sorry."


class Live(commands.Cog):
    setup_steps = ((5, siren_step),)  # run by /setup, see cogs.setup.collect_steps

    def __init__(self, bot: Vezina) -> None:
        self.bot = bot
        self.clock_texts: dict[int, str | None] = {}  # game_id -> period, from live ticks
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
        # game_id -> the last /score image drawn and what it shows
        self.score_images: dict[int, tuple[ScoreCard, bytes]] = {}
        self.card_tasks: set[asyncio.Task[None]] = set()  # end-of-period cards being drawn

    async def cog_load(self) -> None:
        self.summary_loop.start()
        self.topic_loop.start()

    async def cog_unload(self) -> None:
        self.summary_loop.cancel()
        self.topic_loop.cancel()
        for task in self.card_tasks:
            task.cancel()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        guild = main_guild(self.bot)
        if guild is not None:
            await siren_step(self.bot, guild)

    def games(self) -> Games | None:
        """The Games cog, if loaded."""
        return loaded_cog(self.bot, "Games")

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
    async def topic_loop(self) -> None:
        await self.tick_topics()

    @summary_loop.before_loop
    @topic_loop.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def tick_topics(self, now: datetime | None = None) -> None:
        """Mirror the game's period into each live game's text channel topic."""
        now = now or discord.utils.utcnow()
        started = monotonic()
        for game_id, clock in list(self.clock_texts.items()):
            try:
                await self.topic_one(game_id, clock, now, started)
            except Exception:  # one game's failure must not stop the others' topics
                log.exception("game topic for %s failed", game_id)

    async def topic_one(
        self, game_id: int, clock: str | None, now: datetime, started: float
    ) -> None:
        row = await store.get(self.bot.db, game_id)
        if row is None or row.state == State.ARCHIVED or row.text_channel_id is None:
            self.forget(game_id)
            await self.bot.db.kv_delete(store.topic_key(game_id))
            return
        text = topic.topic(row.away, row.home, clock)
        if game_id not in self.topics:  # after a restart: the last edit is in the DB
            self.topics[game_id] = await store.load_topic(self.bot.db, game_id)
        last_text, last_at = self.topics[game_id]
        if not topic.should_update(text, last_text, last_at, now):
            return
        channel = self.bot.get_channel(row.text_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        # bounded: a rate-limit sleep inside edit must not stall the
        # other games' topics that share this loop
        await asyncio.wait_for(channel.edit(topic=text, reason="Game clock"), EDIT_TIMEOUT)
        # when the edit finished, not when the tick began: earlier edits or a
        # rate-limit wait inside this one would otherwise shorten the next gap
        at = now + timedelta(seconds=monotonic() - started)
        self.topics[game_id] = (text, at)
        await store.save_topic(self.bot.db, game_id, text, at)

    def forget(self, game_id: int) -> None:
        """Drop the in-memory state of a game that is over (archived or gone)."""
        self.clock_texts.pop(game_id, None)
        self.topics.pop(game_id, None)
        self.score_images.pop(game_id, None)
        self.catching_up.pop(game_id, None)
        self.missing_goals = {k: v for k, v in self.missing_goals.items() if k[0] != game_id}
        self.skipped_polls = {k: v for k, v in self.skipped_polls.items() if k[0] != game_id}

    async def post_summary(self, game_id: int, now: datetime | None = None) -> bool:
        """Post the game summary once the NHL has published all of it; True when
        posted or given up on (summary_loop then stops asking).

        The summary is the end-of-game card (games.final_card), never an
        incomplete one: until final_card.missing finds nothing left, it waits
        (the game's archive waits with it, lifecycle.next_action). Past
        [games] summary_max_wait_minutes nothing is posted at all."""
        row = await store.get(self.bot.db, game_id)
        if row is None or row.final_at is None:
            return False
        now = now or discord.utils.utcnow()
        if await self.try_summary(row):
            return True
        wait = timedelta(minutes=self.bot.config.games.summary_max_wait_minutes)
        if now - row.final_at < wait:
            return False
        log.warning("game %s: no complete summary after %s; posting none", game_id, wait)
        await store.mark_summary_posted(self.bot.db, game_id)
        return True

    async def try_summary(self, row: GameRow) -> bool:
        """Post the end-of-game card if the NHL has published all it shows
        (True: posted, or the webhook is gone); False to try again later."""
        game_id = row.game_id
        try:
            stars = parse_three_stars(await self.bot.nhl.landing(game_id))
            if not stars:
                return False  # no card without them: don't fetch the rest yet
            boxscore = await self.bot.nhl.boxscore(game_id)
        except httpx.HTTPError as exc:
            log.warning("post-game data for %s unavailable: %s", game_id, exc)
            return False
        goalies = parse_goalies(boxscore)
        card, gaps = await card_posts.build_final_card(self.bot, game_id, stars, goalies, boxscore)
        if card is None or gaps:
            log.info("game %s summary waits for the NHL: %s", game_id, ", ".join(gaps))
            return False
        file = await card_posts.final_card_file(card)
        if file is None:
            return False  # drawing failed (logged): tried again next minute
        games = self.games()
        if games is None:
            return False
        async with games.lock:  # don't race the archive step deleting the webhook
            fresh = await store.get(self.bot.db, game_id)
            if fresh is None or fresh.state != State.FINAL or not fresh.webhook_url:
                return False
            try:
                embed = card_posts.final_embed(card)
                await send_webhook(self.bot, fresh.webhook_url, embed=embed, file=file)
            except discord.NotFound:
                log.warning("webhook for game %s is gone; skipping summary", game_id)
            await store.mark_summary_posted(self.bot.db, game_id)
        return True

    async def underdog(self, pbp: PlayByPlay) -> str:
        """The underdog line for a final game (games.card_posts.underdog)."""
        return await card_posts.underdog(self.bot, pbp)

    def start_period_card(self, row: GameRow, event: PeriodEnd, message_id: int) -> None:
        """Draw the period's card and edit it into its post, in the background
        (the live loop doesn't wait on the extra NHL calls)."""
        task = asyncio.create_task(self.period_card(row.game_id, event, message_id))
        self.card_tasks.add(task)
        task.add_done_callback(self.card_tasks.discard)

    async def period_card(self, game_id: int, event: PeriodEnd, message_id: int) -> None:
        """Edit the end-of-period card into the period's post once it is
        complete: the shift charts lag the game, so it is tried every
        PERIOD_CARD_RETRY until they cover the period (or PERIOD_CARD_WINDOW
        passes: the post keeps its text). An incomplete card is never shown."""
        deadline = monotonic() + PERIOD_CARD_WINDOW
        while True:
            card = await card_posts.build_period_card(
                self.bot, game_id, event, discord.utils.utcnow()
            )
            row = await store.get(self.bot.db, game_id)
            if row is None or not row.webhook_url:
                return
            if card is not None and card.ice is not None:
                try:
                    file = await card_posts.period_card_file(card, self.bot)
                    embed = period_end_image_embed(event, card_posts.period_image_url())
                    await edit_webhook_message(
                        self.bot, row.webhook_url, message_id, embed=embed, file=file
                    )
                    return
                except discord.NotFound:  # the post or its webhook is gone
                    return
                except Exception:  # retried until the deadline
                    log.exception("end-of-period card for %s failed", game_id)
            if monotonic() >= deadline:
                log.warning("game %s: no complete card for %s", game_id, event.fingerprint)
                return
            await sleep(PERIOD_CARD_RETRY)

    @app_commands.command(name="period", description="Current period, clock and score of this game")
    @app_commands.guild_only()
    @per_member()
    async def period(self, interaction: discord.Interaction) -> None:
        channel_id = interaction.channel_id
        game_id = (
            None if channel_id is None else await store.game_for_channel(self.bot.db, channel_id)
        )
        if channel_id is None or game_id is None:
            await interaction.response.send_message(PERIOD_ELSEWHERE, ephemeral=True)
            return
        if (too_soon := self.period_too_soon(channel_id)) is not None:
            await interaction.response.send_message(too_soon, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        answer = await self.period_answer(game_id)
        if isinstance(answer, str):
            await interaction.followup.send(answer)
        else:
            await interaction.followup.send(embed=answer)

    def period_too_soon(self, channel_id: int) -> str | None:
        """/period's per-channel pacing (the !period macro's too): how long to
        wait, or None, the use counted."""
        now = monotonic()
        # expired cooldowns are dropped, so channels long gone don't pile up
        self.period_used = {c: t for c, t in self.period_used.items() if now - t < PERIOD_COOLDOWN}
        wait = PERIOD_COOLDOWN - (now - self.period_used.get(channel_id, -math.inf))
        if wait > 0:
            return f"Someone just asked; try again in {math.ceil(wait)} s."
        self.period_used[channel_id] = now
        return None

    async def period_answer(self, game_id: int) -> str | discord.Embed:
        """/period's answer for a game (the !period macro's too): its status
        embed, or why there is none."""
        try:
            return status_embed(await self.bot.nhl.play_by_play(game_id))
        except httpx.HTTPError as exc:
            log.warning("period lookup for %s failed: %s", game_id, exc)
            return NHL_DOWN
        except Exception:  # unexpected feed shape: still answer
            log.exception("period lookup for %s failed", game_id)
            return NHL_UNREADABLE

    @app_commands.command(
        name="score", description="This game's score and every goal so far (in a game channel)"
    )
    @app_commands.guild_only()
    @per_member()
    async def score(self, interaction: discord.Interaction) -> None:
        channel_id = interaction.channel_id
        game_id = (
            None if channel_id is None else await store.game_for_channel(self.bot.db, channel_id)
        )
        if game_id is None:
            await interaction.response.send_message(SCORE_ELSEWHERE, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        answer = await self.score_answer(game_id)
        if isinstance(answer, str):
            await interaction.followup.send(answer)
        elif answer.png is None:
            await interaction.followup.send(embed=answer.embed)
        else:
            file = discord.File(
                io.BytesIO(answer.png), filename=SCORE_FILENAME, description=answer.alt
            )
            await interaction.followup.send(file=file)

    async def score_answer(self, game_id: int) -> str | ScoreAnswer:
        """/score's answer for a game (the !score macro's too): its score and
        goals drawn as an image (with the text embed, for when it couldn't be
        drawn), or why there are none."""
        try:
            pbp = await self.bot.nhl.play_by_play(game_id)
            embed = score_embed(pbp)
        except httpx.HTTPError as exc:
            log.warning("score lookup for %s failed: %s", game_id, exc)
            return NHL_DOWN
        except Exception:  # unexpected feed shape: still answer
            log.exception("score lookup for %s failed", game_id)
            return NHL_UNREADABLE
        png, alt = await self.score_image(pbp)
        return ScoreAnswer(embed, png, alt)

    async def score_image(self, pbp: PlayByPlay) -> tuple[bytes | None, str]:
        """The game's score image and its alt text; (None, "") if it couldn't
        be drawn. The last image drawn for each game is reused while what it
        shows (its ScoreCard) is unchanged."""
        try:
            card = score_card(pbp, LOGO_DIR)
        except Exception:  # unexpected feed shape: the text embed still answers
            log.exception("score image for %s failed; answering with text", pbp.game_id)
            return None, ""
        alt = alt_text(card)
        cached = self.score_images.get(pbp.game_id)
        if cached is not None and cached[0] == card:
            return cached[1], alt
        try:
            # drawing takes ~0.1 s of CPU: keep it off the event loop
            png = await asyncio.to_thread(render_score, card, card_posts.invite(self.bot))
        except Exception:
            log.exception("score image for %s failed; answering with text", pbp.game_id)
            return None, alt
        self.score_images[pbp.game_id] = (card, png)
        return png, alt

    async def handle(self, row: GameRow, pbp: PlayByPlay) -> None:
        """One live tick of a game (Games.live_tick calls it, under its lock)."""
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
                # never past a play held as malformed (todo.through stops below it)
                reached = min(event.sort_order, todo.through)
                if isinstance(event, PeriodEnd) and event.ends_game:
                    # the game summary (post_summary) takes its place
                    await store.save_sort_order(db, row.game_id, reached)
                    continue
                post = posted.get(event.fingerprint)
                if post is None:
                    post = await self.send_event(row, url, event)
                elif isinstance(event, Once):  # republished: already announced
                    await store.save_sort_order(db, row.game_id, reached)
                    continue
                else:  # a republished goal or power play: edit, don't repost
                    try:
                        post = await self.edit_post(row, event, post)
                    except Exception:  # refresh_posts retries it once the cursor is past
                        log.exception(
                            "editing %s of game %s failed", event.fingerprint, row.game_id
                        )
                if post is not None:  # kept current: a later copy in this plan compares with it
                    posted[event.fingerprint] = post
                await store.save_sort_order(db, row.game_id, reached)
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

    async def send_event(self, row: GameRow, url: str, event: GameEvent) -> LivePost | None:
        """Post a new event with its GIF and remember its message (None if the
        webhook returned none)."""
        gif = await event_gif(self.bot.db, event)
        image, file = media(gif, default_for(event.key))
        msg = await send_webhook(
            self.bot,
            url,
            embed=event_embed(event, image, self.siren()),
            file=file,
            wait=True,  # every event is a Tracked or Once: remember its message
        )
        try:  # the DM copies must never cost the post its save (it would post again)
            self.mirror(row, event, gif, msg)
        except Exception:
            log.exception("queueing DM updates of game %s failed", row.game_id)
        if msg is None:
            return None
        signature = event.signature if isinstance(event, Goal | PowerPlay) else event.fingerprint
        post = LivePost(msg.id, signature, gif)
        await live_posts.save(self.bot.db, row.game_id, event.fingerprint, post)
        if isinstance(event, PeriodEnd):
            self.start_period_card(row, event, msg.id)
        return post

    def mirror(self, row: GameRow, event: GameEvent, gif: str | None, msg: Any) -> None:
        """Queue DM copies of a new event post for the game's /updates subscribers.
        The GIF is the team's link, else the upload's link on the posted message
        (`msg`, None if the webhook returned none): DMs don't upload it again."""
        updates: GameUpdates | None = loaded_cog(self.bot, "GameUpdates")
        if updates is None:
            return
        uploaded = [a.url for a in getattr(msg, "attachments", ())]
        image = gif if gif and is_url(gif) else next(iter(uploaded), None)
        embed = event_embed(event, image, self.siren())
        updates.queue(row, embed, final=isinstance(event, GameEnd))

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

    async def safely(self, edit: Awaitable[object], row: GameRow, fingerprint: str) -> None:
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
        updates: GameUpdates | None = loaded_cog(self.bot, "GameUpdates")
        if updates is not None:
            note = overturned_note(row.away, row.home, fingerprint, post.signature)
            updates.queue_note(row, note)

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
        self,
        row: GameRow,
        post: LivePost,
        embed: discord.Embed,
        file: discord.File | None,
        drop_files: bool = False,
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
