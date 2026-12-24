"""/contract <player>: an NHL player's contract, posted in the channel.

Names are matched against an index of every player on an NHL roster
(vezina.contracts.players), rebuilt from the NHL API once a day and kept in kv
(`contracts:players`) so suggestions work right after a restart. Picking a
suggestion sends the player's NHL id; typed text is matched forgivingly, and
when several players fit, only the caller is shown the list to choose from.
A name on no roster (a prospect, a player in the minors) is looked up on
CapWages as typed. Contracts come from CapWages (vezina.contracts.client).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks

from vezina.contracts import players as roster
from vezina.contracts.capwages import current_season
from vezina.contracts.client import CapWagesClient
from vezina.contracts.players import MAX_QUERY_LENGTH, PlayerIndex
from vezina.contracts.view import contract_embed, did_you_mean, not_found
from vezina.nhl.teams import TEAMS
from vezina.services.choices import MAX_CHOICES
from vezina.services.cooldowns import per_member
from vezina.services.loops import survive

if TYPE_CHECKING:
    from vezina.bot import Vezina

log = logging.getLogger(__name__)
KV_PLAYERS = "contracts:players"
KV_BUILT = "contracts:players_built"  # ISO time of the last full rebuild
REBUILD_EVERY = timedelta(hours=24)
ROSTER_CONCURRENCY = 4
UNREACHABLE = "Couldn't reach CapWages (the contract source) right now; try again in a minute."


class Contracts(commands.Cog):
    def __init__(self, bot: Vezina, capwages: CapWagesClient | None = None) -> None:
        self.bot = bot
        self.capwages = capwages or CapWagesClient()
        self.index = PlayerIndex()

    async def cog_load(self) -> None:
        self.index = PlayerIndex(roster.loads(await self.bot.db.kv_get(KV_PLAYERS)))
        self.keep_index.start()

    async def cog_unload(self) -> None:
        self.keep_index.cancel()
        await self.capwages.close()

    @tasks.loop(hours=1)
    @survive
    async def keep_index(self) -> None:
        if not await self.index_is_stale(datetime.now(UTC)):
            return
        await self.rebuild_index()

    @keep_index.before_loop
    async def before_keep_index(self) -> None:
        await self.bot.wait_until_ready()

    async def index_is_stale(self, now: datetime) -> bool:
        built = await self.bot.db.kv_get(KV_BUILT)
        try:
            at = datetime.fromisoformat(built) if built else None
        except ValueError:
            at = None
        return not len(self.index) or at is None or now - at >= REBUILD_EVERY

    async def rebuild_index(self) -> int:
        """Re-read every roster; a team whose roster fails keeps its old players
        (and the rebuild is retried within the hour). Returns the player count."""
        limit = asyncio.Semaphore(ROSTER_CONCURRENCY)

        async def one(abbrev: str) -> dict[str, Any]:
            async with limit:
                return await self.bot.nhl.roster(abbrev)

        results = await asyncio.gather(*(one(t.abbrev) for t in TEAMS), return_exceptions=True)
        players: list[roster.Player] = []
        failed = set()
        for team, result in zip(TEAMS, results, strict=True):
            if isinstance(result, BaseException):
                log.warning("contracts: roster of %s failed: %s", team.abbrev, result)
                failed.add(team.abbrev)
            else:
                players += roster.parse_roster(result, team.abbrev)
        players += [p for p in self.index.players if p.team in failed]
        if not players:
            return len(self.index)
        self.index = PlayerIndex(players)
        await self.bot.db.kv_set(KV_PLAYERS, roster.dumps(self.index.players))
        if not failed:
            await self.bot.db.kv_set(KV_BUILT, datetime.now(UTC).isoformat())
        return len(self.index)

    @app_commands.command(
        name="contract", description="An NHL player's contract: cap hit, term, clauses"
    )
    @per_member()
    @app_commands.describe(player="The player's name, e.g. quinn hughes")
    @app_commands.guild_only()
    async def contract(
        self,
        interaction: discord.Interaction,
        player: app_commands.Range[str, 1, MAX_QUERY_LENGTH],
    ) -> None:
        text = player.strip()
        resolution = self.index.resolve(text)
        if resolution.player is None and resolution.candidates:
            await interaction.response.send_message(
                did_you_mean(text, resolution.candidates), ephemeral=True
            )
            return
        await interaction.response.defer(thinking=True)
        try:
            if resolution.player is not None:
                found = await self.capwages.find(resolution.player)
            else:
                found = await self.capwages.guess(text)
        except httpx.HTTPError as exc:
            log.warning("/contract %r: CapWages error: %s", text, exc)
            await self.fail(interaction, UNREACHABLE)
            return
        if found is None:
            if resolution.player is not None:
                message = f"CapWages has no contract page for {resolution.player.name}."
            else:
                message = not_found(text)
            await self.fail(interaction, message)
            return
        season = current_season(datetime.now(UTC).date())
        await interaction.followup.send(embed=contract_embed(found, season))

    @contract.autocomplete("player")
    async def player_autocomplete(
        self, _interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return [
            app_commands.Choice(name=p.label, value=str(p.nhl_id))
            for p in self.index.search(current[:MAX_QUERY_LENGTH], MAX_CHOICES)
        ]

    async def fail(self, interaction: discord.Interaction, text: str) -> None:
        """Replace the public "thinking…" with a note only the caller sees."""
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            log.debug("/contract: could not delete the thinking message", exc_info=True)
        await interaction.followup.send(text, ephemeral=True)


async def setup(bot: Vezina) -> None:
    await bot.add_cog(Contracts(bot))
