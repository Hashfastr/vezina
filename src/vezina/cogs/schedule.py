"""/schedule, /nextgame and /tv: upcoming games and where to watch them, each
answer visible only to the caller.

/schedule, in a team's category (or a thread under one of its channels): that
team's next games. Anywhere else: every game in the next two days. A game with a
Discord scheduled event (cogs.game_events) links to it.

/nextgame team: that team's next game (anywhere): opponent, date and time,
venue, broadcasts and its Discord event.

/tv: where to watch this game channel's game. Discord can't hide a bot's slash
command per channel, so it is listed everywhere and answers elsewhere with a
pointer to the game channels.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from vezina.games import event_store, schedule_view, store
from vezina.games.command_texts import TV_ELSEWHERE
from vezina.games.live_render import team_colour
from vezina.games.render import team_name, watch_text
from vezina.games.sched_events import event_url
from vezina.games.store import GameRow
from vezina.nhl.models import ScheduledGame
from vezina.nhl.teams import Team, find_team
from vezina.services.choices import team_autocomplete
from vezina.services.cooldowns import per_member
from vezina.services.emojis import team_emoji
from vezina.services.text import EMBED_DESCRIPTION_MAX, EMBED_FIELD_MAX, NHL_DOWN, clip
from vezina.teammods.store import team_for_channel

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
COLOUR = 0x4B5260


class Schedule(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    @app_commands.command(
        name="schedule",
        description="Upcoming games: this team's next 5 here, or the next 2 days elsewhere",
    )
    @per_member()
    @app_commands.guild_only()
    async def schedule(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        team = team_for_channel(interaction.channel)
        try:
            embed = await self.build(team, interaction.guild, datetime.now(UTC))
        except httpx.HTTPError as exc:
            log.warning("/schedule: NHL API error: %s", exc)
            await interaction.followup.send(
                "Couldn't reach the NHL schedule right now; try again in a minute.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def build(self, team: Team | None, guild: Any, now: datetime) -> discord.Embed:
        def label(abbrev: str) -> str:
            emoji = team_emoji(guild, abbrev) if guild is not None else abbrev
            return abbrev if emoji == abbrev else f"{emoji} {abbrev}"

        if team is not None:
            games = schedule_view.next_team_games(
                await self.bot.nhl.club_schedule(team.abbrev), now
            )
            lines = [schedule_view.team_line(g, team.abbrev, label) for g in games]
            title = f"{team.name}: next {schedule_view.TEAM_GAMES} games"
            colour = team.color
            empty = "No upcoming games scheduled."
        else:
            games = schedule_view.next_league_games(await self.bot.nhl.schedule(), now)
            lines = [schedule_view.league_line(g, label) for g in games]
            title = "NHL games in the next 2 days"
            colour = COLOUR
            empty = "No games in the next 2 days."
        lines = await self.link_events(games, lines, guild)
        return discord.Embed(title=title, description="\n".join(lines) or empty, colour=colour)

    @app_commands.command(
        name="nextgame", description="A team's next game: when, where, where to watch"
    )
    @app_commands.describe(team="Team abbreviation or name")
    @app_commands.autocomplete(team=team_autocomplete)
    @per_member()
    @app_commands.guild_only()
    async def nextgame(self, interaction: discord.Interaction, team: str) -> None:
        picked = find_team(team)
        if picked is None:
            await interaction.response.send_message(
                f"Unknown team {team!r}; use an abbreviation like CHI.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            embed = await self.next_game_embed(picked, interaction.guild, datetime.now(UTC))
        except httpx.HTTPError as exc:
            log.warning("/nextgame: NHL API error: %s", exc)
            await interaction.followup.send(NHL_DOWN, ephemeral=True)
            return
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def next_game_embed(self, team: Team, guild: Any, now: datetime) -> discord.Embed:
        def label(abbrev: str) -> str:
            emoji = team_emoji(guild, abbrev) if guild is not None else abbrev
            name = team_name(abbrev)
            return name if emoji == abbrev else f"{emoji} {name}"

        embed = discord.Embed(title=f"{team.name}: next game", colour=team.color)
        game = schedule_view.next_game(await self.bot.nhl.club_schedule(team.abbrev), now)
        if game is None:
            embed.description = "No upcoming games scheduled."
            return embed
        link = None
        if guild is not None:
            event_id = (await event_store.event_ids(self.bot.db, [game.id])).get(game.id)
            link = None if event_id is None else event_url(guild.id, event_id)
        embed.description = "\n".join(schedule_view.next_game_lines(game, team.abbrev, label, link))
        watch = watch_text(game.broadcasts, game.away, game.home)
        embed.add_field(name="📺 Where to watch", value=clip(watch, EMBED_FIELD_MAX))
        return embed

    @app_commands.command(name="tv", description="Where to watch this game (in a game channel)")
    @per_member()
    @app_commands.guild_only()
    async def tv(self, interaction: discord.Interaction) -> None:
        channel_id = interaction.channel_id
        game_id = (
            None if channel_id is None else await store.game_for_channel(self.bot.db, channel_id)
        )
        row = None if game_id is None else await store.get(self.bot.db, game_id)
        if row is None:
            await interaction.response.send_message(TV_ELSEWHERE, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        answer = await self.tv_answer(row)
        if isinstance(answer, str):
            await interaction.followup.send(answer, ephemeral=True)
        else:
            await interaction.followup.send(embed=answer, ephemeral=True)

    async def tv_answer(self, row: GameRow) -> str | discord.Embed:
        """/tv's answer for a game (the !tv macro's too): where to watch it,
        or NHL_DOWN."""
        try:
            landing = await self.bot.nhl.landing(row.game_id, cached=True)
        except httpx.HTTPError as exc:
            log.warning("/tv: NHL API error for %s: %s", row.game_id, exc)
            return NHL_DOWN
        broadcasts = landing.get("tvBroadcasts")  # watch_text skips junk entries
        listed: list[Mapping[str, Any]] = broadcasts if isinstance(broadcasts, list) else []
        return discord.Embed(
            title=f"📺 Where to watch {team_name(row.away)} @ {team_name(row.home)}",
            description=clip(watch_text(listed, row.away, row.home), EMBED_DESCRIPTION_MAX),
            colour=team_colour(row.home),
        )

    async def link_events(
        self, games: list[ScheduledGame], lines: list[str], guild: Any
    ) -> list[str]:
        """Append '· [Event](…)' to the line of each game that has an event,
        earliest first, as long as the embed stays within Discord's limit."""
        if guild is None or not games:
            return lines
        events = await event_store.event_ids(self.bot.db, (g.id for g in games))
        out = list(lines)
        room = EMBED_DESCRIPTION_MAX - len("\n".join(out))
        for i, game in enumerate(games):
            if game.id not in events:
                continue
            link = f" · [Event]({event_url(guild.id, events[game.id])})"
            if len(link) > room:
                break
            out[i] += link
            room -= len(link)
        return out


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Schedule(bot))
