"""The end-of-period and end-of-game cards as Discord attachments.

Shared by the live posts (cogs.live) and the moderators' replay (/gamesim,
cogs.game_sim): fetch what a card needs from the NHL (and the odds cache),
build it (games.period_card, games.final_card) and draw it off the event
loop. Every failure is logged and turns into None (no card: the caller posts
its text instead); a card's optional parts (ice time, photos, the underdog
line) are left out when their data is unavailable.
"""

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

import discord

from vezina.games import final_card, period_card
from vezina.games.card import Invite
from vezina.games.events import PeriodEnd
from vezina.games.underdog import underdog_text
from vezina.nhl.models import GoalieLine, PlayByPlay, Star
from vezina.nhl.toi import parse_roster, parse_shifts
from vezina.odds import cache as odds_cache
from vezina.services.emojis import IMAGE_LOGO_DIR as LOGO_DIR

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)


async def build_period_card(
    bot: Vezina, game_id: int, event: PeriodEnd, now: datetime
) -> period_card.PeriodCard | None:
    """The period's card from the NHL's current data; None if the
    play-by-play is unavailable. Without the boxscore or shift charts it has
    no ice time (yet: they lag the game)."""
    try:
        pbp = await bot.nhl.play_by_play(game_id)
    except Exception:
        log.warning("end-of-period card for %s: play-by-play unavailable", game_id)
        return None
    shifts, roster = None, None
    try:
        boxscore, charts = await asyncio.gather(
            bot.nhl.boxscore(game_id), bot.nhl.shift_charts(game_id)
        )
        shifts, roster = parse_shifts(charts), parse_roster(boxscore)
    except Exception as exc:
        log.warning("end-of-period card for %s: no shift data yet: %r", game_id, exc)
    try:
        return period_card.period_card(pbp, event, now, shifts, roster, LOGO_DIR)
    except Exception:
        log.exception("end-of-period card for %s: feed unreadable", game_id)
        return None


def invite(bot: Vezina) -> Invite:
    """The server's name and invite link for the bottom of the game images
    ([bot] server_name / invite_link; env SERVER_NAME / INVITE_LINK)."""
    return Invite(bot.config.bot.server_name, bot.config.bot.invite_link)


async def period_card_file(card: period_card.PeriodCard, bot: Vezina) -> discord.File:
    """The card drawn (~0.1 s of CPU, so off the event loop) as an attachment,
    for an embed's `attachment://period.png` image, the server's invite at its
    bottom."""
    png = await asyncio.to_thread(period_card.render, card, invite(bot))
    return discord.File(
        io.BytesIO(png), filename=period_card.FILENAME, description=period_card.alt_text(card)
    )


def period_image_url() -> str:
    return f"attachment://{period_card.FILENAME}"


async def underdog(bot: Vezina, pbp: PlayByPlay) -> str:
    """The underdog line for a final game, from the closing moneyline in the
    odds cache; "" with [parlays] off (no cache), no odds or no upset."""
    winner = final_card.winner_of(pbp)
    if bot.odds_db is None or winner is None:
        return ""
    loser = pbp.home.abbrev if winner == pbp.away.abbrev else pbp.away.abbrev
    try:
        prices = await odds_cache.moneylines(bot.odds_db, pbp.game_id)
    except Exception:
        log.exception("closing odds of game %s unreadable", pbp.game_id)
        return ""
    return underdog_text(winner, loser, prices, bot.config.games.underdog_max_chance)


async def build_final_card(
    bot: Vezina,
    game_id: int,
    stars: Sequence[Star],
    goalies: Sequence[GoalieLine],
    boxscore: dict[str, Any],
) -> tuple[final_card.FinalCard | None, tuple[str, ...]]:
    """The end-of-game card and what the NHL hasn't published for it yet
    (final_card.missing: post only when that is empty). (None, why) when the
    feed can't be read."""
    try:
        pbp = await bot.nhl.play_by_play(game_id)
        known = [s for s in stars if s.player_id is not None and s.headshot]
        fetched = await asyncio.gather(*(bot.nhl.headshot(s.headshot) for s in known))
        photos = {
            s.player_id: photo
            for s, photo in zip(known, fetched, strict=True)
            if s.player_id is not None and photo is not None
        }
        line = await underdog(bot, pbp)
        card = final_card.final_card(
            pbp,
            stars,
            goalies,
            boxscore,
            photos,
            line,
            LOGO_DIR,
            invite=invite(bot),
        )
        return card, final_card.missing(pbp, stars, goalies, boxscore, photos)
    except Exception:
        log.exception("end-of-game card for %s failed", game_id)
        return None, ("a readable feed",)


async def final_card_file(card: final_card.FinalCard) -> discord.File | None:
    """The card drawn (off the event loop) as an attachment; None if drawing
    failed (post the summary embed instead)."""
    try:
        png = await asyncio.to_thread(final_card.render, card)
    except Exception:
        log.exception("drawing the end-of-game card failed")
        return None
    return discord.File(
        io.BytesIO(png), filename=final_card.FILENAME, description=final_card.alt_text(card)
    )


def final_embed(card: final_card.FinalCard) -> discord.Embed:
    """The game summary post: a title over the card, which shows the score
    (so the text doesn't repeat it)."""
    away, home = card.score.away, card.score.home
    winner = home if card.winner == home.abbrev else away
    embed = discord.Embed(
        title=f"Game summary: {away.abbrev} at {home.abbrev}",
        colour=discord.Colour.from_rgb(*winner.color),
    )
    embed.set_image(url=f"attachment://{final_card.FILENAME}")
    return embed
