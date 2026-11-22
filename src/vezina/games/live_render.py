"""Pure rendering of live game events as Discord embeds (no I/O)."""

from __future__ import annotations

import discord

from vezina.games.events import CatchingUp, GameEnd, GameEvent, Goal, PeriodEnd, PowerPlay
from vezina.nhl.teams import BY_ABBREV

STRENGTH_LABELS = {"PP": "Power-play goal", "SH": "Short-handed goal", "EV": "Even strength"}


def team_colour(abbrev: str | None) -> discord.Colour:
    team = BY_ABBREV.get(abbrev) if abbrev else None
    return discord.Colour(team.color) if team else discord.Colour.default()


def period_label(period: int, period_type: str) -> str:
    """'1st', '2nd', '3rd', 'OT', '2OT' (playoffs), 'SO'."""
    if period_type == "SO":
        return "SO"
    if period_type == "OT" or period > 3:
        overtime = period - 3
        return "OT" if overtime <= 1 else f"{overtime}OT"
    return {1: "1st", 2: "2nd", 3: "3rd"}.get(period, f"P{period}")


def _goal(e: Goal) -> discord.Embed:
    title = f"🚨 {e.team} GOAL!" if e.strength == "EV" else f"🚨 {e.team} {e.strength} GOAL!"
    total = f" ({e.scorer_total})" if e.scorer_total else ""
    embed = discord.Embed(title=title, description=f"**{e.scorer}**{total}")
    embed.add_field(name="Assists", value=", ".join(e.assists) or "Unassisted")
    embed.add_field(name="Score", value=str(e.score))
    embed.set_footer(
        text=f"{STRENGTH_LABELS[e.strength]} · {e.time} {period_label(e.period, e.period_type)}"
    )
    return embed


def _powerplay(e: PowerPlay) -> discord.Embed:
    who = f"{e.player} ({e.penalized_team})" if e.player else e.penalized_team
    embed = discord.Embed(
        title=f"⚡ {e.team} POWER PLAY",
        description=f"{who}: {e.minutes} min for {e.penalty.lower()}",
    )
    embed.set_footer(text=f"{e.time} {period_label(e.period, e.period_type)}")
    return embed


def _period_end(e: PeriodEnd) -> discord.Embed:
    return discord.Embed(
        title=f"⏱️ End of {period_label(e.period, e.period_type)}", description=str(e.score)
    )


def _game_end(e: GameEnd) -> discord.Embed:
    suffix = "" if e.decided_in == "REG" else f" ({e.decided_in})"
    title = f"🏆 {e.winner} WIN!" if e.winner else "Final"
    return discord.Embed(title=title, description=f"Final{suffix}: {e.score}")


def event_embed(event: GameEvent, gif_url: str | None = None) -> discord.Embed:
    """Embed for one event, coloured for its team, with the GIF as the image."""
    match event:
        case Goal():
            embed = _goal(event)
        case PowerPlay():
            embed = _powerplay(event)
        case PeriodEnd():
            embed = _period_end(event)
        case GameEnd():
            embed = _game_end(event)
    embed.colour = team_colour(event.team)
    if gif_url:
        embed.set_image(url=gif_url)
    return embed


def catch_up_embed(summary: CatchingUp) -> discord.Embed:
    return discord.Embed(
        title="⏩ Catching up",
        description=(
            f"Skipped {summary.skipped} older update(s); posting goals only.\n"
            f"Current score: {summary.score}"
        ),
        colour=team_colour(summary.score.leader),
    )
