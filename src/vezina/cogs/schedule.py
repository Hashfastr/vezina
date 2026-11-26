"""/schedule: upcoming games, visible only to the caller.

In a team's category (or a thread under one of its channels): that team's next
games. Anywhere else: every game in the next two days.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from vezina.games import schedule_view
from vezina.nhl.teams import Team
from vezina.services.emojis import team_emoji
from vezina.teammods.store import team_for_category_name

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
COLOUR = 0x4B5260


def channel_team(channel: Any) -> Team | None:
    """The team whose category `channel` (or a thread's parent) sits in. None
    for a thread whose parent isn't cached (Thread.category would raise)."""
    if isinstance(channel, discord.Thread):
        channel = channel.parent
    category = getattr(channel, "category", None)
    return team_for_category_name(getattr(category, "name", None))


class Schedule(commands.Cog):
    def __init__(self, bot: Vezina) -> None:
        self.bot = bot

    @app_commands.command(
        name="schedule",
        description="Upcoming games: this team's next 5 here, or the next 2 days elsewhere",
    )
    @app_commands.guild_only()
    async def schedule(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        team = channel_team(interaction.channel)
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
        return discord.Embed(title=title, description="\n".join(lines) or empty, colour=colour)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Schedule(bot))
