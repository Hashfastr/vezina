"""/schedule: upcoming games, visible only to the caller.

In a team's category (or a thread under one of its channels): that team's next
games. Anywhere else: every game in the next two days. A game with a Discord
scheduled event (cogs.game_events) links to it.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from vezina.games import event_store, schedule_view
from vezina.games.sched_events import event_url
from vezina.nhl.models import ScheduledGame
from vezina.nhl.teams import Team
from vezina.services.cooldowns import per_member
from vezina.services.emojis import team_emoji
from vezina.services.text import EMBED_DESCRIPTION_MAX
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
