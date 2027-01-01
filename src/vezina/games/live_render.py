"""Pure rendering of live game events as Discord embeds (no I/O)."""

from __future__ import annotations

from dataclasses import dataclass

import discord

from vezina.games.events import (
    Attempt,
    CatchingUp,
    GameEnd,
    GameEvent,
    Goal,
    PeriodEnd,
    PeriodStart,
    PowerPlay,
    goal_identity,
    shootout,
    tracked,
)
from vezina.nhl.models import FINAL_STATES, LIVE_STATES, PlayByPlay
from vezina.nhl.teams import BY_ABBREV
from vezina.services.text import EMBED_DESCRIPTION_MAX, EMBED_FIELD_MAX, MESSAGE_MAX, clip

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


def headline(text: str, siren: str) -> str:
    """'### <siren> NYR PP GOAL! <siren>'. In the description, not the title,
    because Discord renders custom emojis there but not in embed titles."""
    return f"### {siren} {text} {siren}"


def _goal(e: Goal, siren: str) -> discord.Embed:
    text = f"{e.team} GOAL!" if e.strength == "EV" else f"{e.team} {e.strength} GOAL!"
    total = f" ({e.scorer_total})" if e.scorer_total else ""
    embed = discord.Embed(description=f"{headline(text, siren)}\n**{e.scorer}**{total}")
    embed.add_field(name="Assists", value=", ".join(e.assists) or "Unassisted")
    embed.add_field(name="Score", value=str(e.score))
    embed.set_footer(
        text=f"{STRENGTH_LABELS[e.strength]} · {e.time} {period_label(e.period, e.period_type)}"
    )
    return embed


def _powerplay(e: PowerPlay) -> discord.Embed:
    who = f"{e.player} ({e.penalized_team})" if e.player else e.penalized_team
    what = f"for {e.penalty.lower()}" if e.detailed else f"{e.penalty.lower()} (details to come)"
    embed = discord.Embed(
        title=f"{e.team} POWER PLAY", description=f"{who}: {e.minutes} min {what}"
    )
    embed.set_footer(text=f"{e.time} {period_label(e.period, e.period_type)}")
    return embed


def _period_start(e: PeriodStart) -> discord.Embed:
    if e.period_type == "SO":
        return discord.Embed(title="🎯 Shootout!", description=str(e.score))
    return discord.Embed(
        title=f"🏒 Start of {period_label(e.period, e.period_type)}", description=str(e.score)
    )


def period_end_image_embed(e: PeriodEnd, image_url: str) -> discord.Embed:
    """The period-end post once its card is in: the title over the image,
    which shows the score (so the text doesn't repeat it)."""
    embed = event_embed(e, image_url)
    embed.description = None
    return embed


def _period_end(e: PeriodEnd) -> discord.Embed:
    return discord.Embed(
        title=f"End of {period_label(e.period, e.period_type)}", description=str(e.score)
    )


def _attempt(a: Attempt) -> str:
    return f"✅ {a.shooter}" if a.scored else f"❌ {a.shooter} ({a.outcome})"


def add_shootout(embed: discord.Embed, attempts: tuple[Attempt, ...], teams: list[str]) -> None:
    """One inline field per team: '<team> · goals/attempts' over its shooters."""
    for team in teams:
        mine = [a for a in attempts if a.team == team]
        goals = sum(a.scored for a in mine)
        lines = "\n".join(_attempt(a) for a in mine) or "No attempts"
        embed.add_field(
            name=f"{team} shootout · {goals}/{len(mine)}", value=lines[:EMBED_FIELD_MAX]
        )


def _game_end(e: GameEnd, siren: str) -> discord.Embed:
    suffix = "" if e.decided_in == "REG" else f" ({e.decided_in})"
    final = f"Final{suffix}: {e.score}"
    if not e.winner:
        embed = discord.Embed(title="Final", description=final)
    else:
        embed = discord.Embed(description=f"{headline(f'{e.winner} WIN!', siren)}\n{final}")
    if e.shootout:
        add_shootout(embed, e.shootout, [e.score.away, e.score.home])
    return embed


def event_embed(event: GameEvent, gif_url: str | None = None, siren: str = "🚨") -> discord.Embed:
    """Embed for one event, coloured for its team, with the GIF as the image.
    `siren` flanks goal and win headlines (the guild's animated emoji)."""
    match event:
        case Goal():
            embed = _goal(event, siren)
        case PowerPlay():
            embed = _powerplay(event)
        case PeriodStart():
            embed = _period_start(event)
        case PeriodEnd():
            embed = _period_end(event)
        case GameEnd():
            embed = _game_end(event, siren)
    embed.colour = team_colour(event.team)
    if gif_url:
        embed.set_image(url=gif_url)
    return embed


def offsetting_embed(fingerprint: str) -> discord.Embed:
    """Replaces a power-play post once a coincidental penalty cancels it."""
    _, period, team, time = fingerprint.split(":", 3)
    return discord.Embed(
        title="⚖️ No power play",
        description=f"Offsetting penalties ({team} and opponent)",
        colour=team_colour(team),
    ).set_footer(text=f"{time} {period_label(int(period), 'REG')}")


def rescinded_embed(fingerprint: str) -> discord.Embed:
    """Replaces a power-play post once its penalty disappears from the feed."""
    _, period, team, time = fingerprint.split(":", 3)
    return discord.Embed(
        title="⚖️ No power play",
        description=f"Penalty on {team} rescinded",
        colour=discord.Colour.dark_grey(),
    ).set_footer(text=f"{time} {period_label(int(period), 'REG')}")


def overturned_embed(fingerprint: str, scorer: str | None) -> discord.Embed:
    """Replaces a goal post once the goal disappears from the feed (overturned)."""
    _, period, score = fingerprint.split(":", 2)
    who = f"{scorer}'s goal" if scorer else "The goal"
    return discord.Embed(
        title="❌ No goal",
        description=f"{who} was overturned (score was {score})",
        colour=discord.Colour.dark_grey(),
    ).set_footer(text=period_label(int(period), "REG"))


def overturned_note(away: str, home: str, fingerprint: str, signature: str) -> str:
    """The /updates DM line for a goal taken back, from its post's fingerprint
    and signature. The scoring team isn't stored with the post: the score the
    goal made stands in for it."""
    _, period, score = fingerprint.split(":", 2)
    away_goals, home_goals = score.split("-", 1)
    identity = goal_identity(signature)
    scorer, time = identity if identity is not None else ("", "")
    who = f"{scorer}'s goal" if scorer else "The goal"
    when = f" at {time} of the {period_label(int(period), 'REG')}" if time else ""
    return f"❌ No goal: {who}{when} ({away} {away_goals} - {home_goals} {home}) was taken back."


def catch_up_embed(summary: CatchingUp) -> discord.Embed:
    return discord.Embed(
        title="⏩ Catching up",
        description=(
            f"Skipped {summary.skipped} older update(s); posting goals only.\n"
            f"Current score: {summary.score}"
        ),
        colour=team_colour(summary.score.leader),
    )


def status_line(pbp: PlayByPlay) -> str:
    """Human summary of where a game is, e.g. '2nd · 12:34 remaining'."""
    clock = pbp.clock
    if pbp.state in FINAL_STATES:
        suffix = "" if clock is None or clock.period_type == "REG" else f"/{clock.period_type}"
        return f"Final{suffix}"
    if pbp.state not in LIVE_STATES or clock is None:
        when = discord.utils.format_dt(pbp.start_utc, "R") if pbp.start_utc else "soon"
        return f"Not started · puck drop {when}"
    label = period_label(clock.period, clock.period_type)
    if clock.in_intermission:
        return f"{label} intermission · {clock.time_remaining} left"
    if clock.period_type == "SO":
        return "Shootout in progress"
    stopped = "" if clock.running else " (clock stopped)"
    return f"{label} · {clock.time_remaining} remaining{stopped}"


def status_embed(pbp: PlayByPlay) -> discord.Embed:
    """Scoreline, period/clock and shots for a game."""
    away, home = pbp.away, pbp.home
    embed = discord.Embed(
        title=f"{away.abbrev} {away.score} - {home.score} {home.abbrev}",
        description=status_line(pbp),
        colour=team_colour(home.abbrev),
    )
    if pbp.state in LIVE_STATES | FINAL_STATES:
        embed.add_field(name="Shots", value=f"{away.abbrev} {away.sog} - {home.sog} {home.abbrev}")
    embed.set_footer(text=f"Game {pbp.game_id}")
    return embed


def goal_line(e: Goal) -> str:
    """'**2nd 12:34** · EDM · McDavid (12) (Draisaitl, Bouchard) · PP · EDM 2 - 1 CAR'."""
    total = f" ({e.scorer_total})" if e.scorer_total else ""
    assists = ", ".join(e.assists) or "unassisted"
    strength = "" if e.strength == "EV" else f" · {e.strength}"
    when = f"{period_label(e.period, e.period_type)} {e.time}"
    return f"**{when}** · {e.team} · {e.scorer}{total} ({assists}){strength} · {e.score}"


def score_embed(pbp: PlayByPlay) -> discord.Embed:
    """/score: status_embed plus every goal so far, both teams, in the order
    scored (by the running score: each goal adds one), and a shootout's tally."""
    embed = status_embed(pbp)
    goals = [e for e in tracked(pbp) if isinstance(e, Goal)]
    goals.sort(key=lambda g: g.score.away_goals + g.score.home_goals)
    lines = [goal_line(g) for g in goals] or ["No goals yet."]
    text = f"{embed.description}\n\n" + "\n".join(lines)
    embed.description = clip(text, EMBED_DESCRIPTION_MAX)
    attempts = shootout(pbp)
    if attempts:
        add_shootout(embed, attempts, [pbp.away.abbrev, pbp.home.abbrev])
    return embed


@dataclass(frozen=True)
class ScoreAnswer:
    """/score's answer for a game (the !score macro's too): the score drawn as an
    image (games.score_image), with its alt text, and the text embed to answer
    with when the image couldn't be drawn (`png` None)."""

    embed: discord.Embed
    png: bytes | None
    alt: str


def spoiler_text(embed: discord.Embed) -> str:
    """An embed's text as one spoiler (||...||), blurred until each reader
    clicks it: a public answer that mustn't show the score at a glance (!score
    when its image couldn't be drawn; an embed can't be a spoiler). Clipped to
    one message."""
    parts = [embed.title, embed.description, *(f"{f.name}\n{f.value}" for f in embed.fields)]
    text = "\n\n".join(p for p in parts if p)
    return f"||{clip(text, MESSAGE_MAX - 4)}||"
