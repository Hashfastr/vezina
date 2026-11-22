"""Bot construction: intents, shared services, and cog loading."""

from __future__ import annotations

import logging
import pkgutil

import discord
from discord.ext import commands

from vezina import cogs
from vezina.config import Config
from vezina.db import Database
from vezina.nhl.client import NHLClient

log = logging.getLogger(__name__)


def cog_modules() -> list[str]:
    """Every module in vezina.cogs is an extension exposing `async setup(bot)`."""
    return sorted(f"{cogs.__name__}.{m.name}" for m in pkgutil.iter_modules(cogs.__path__))


# What the bot actually uses (README "Discord application settings"); no
# Administrator, so a leaked token can't wipe the server.
BOT_PERMISSIONS = discord.Permissions(
    view_channel=True,
    send_messages=True,
    send_messages_in_threads=True,
    embed_links=True,
    attach_files=True,
    read_message_history=True,
    add_reactions=True,
    use_external_emojis=True,
    manage_roles=True,
    manage_channels=True,
    manage_expressions=True,
    manage_webhooks=True,
    manage_messages=True,
    manage_threads=True,
    moderate_members=True,
    ban_members=True,
    connect=True,
    set_voice_channel_status=True,
)


def invite_url(application_id: int | None) -> str:
    """OAuth2 link adding the bot user (scope `bot`) plus slash commands, with
    the least-privilege BOT_PERMISSIONS."""
    return (
        f"https://discord.com/oauth2/authorize?client_id={application_id}"
        f"&scope=bot+applications.commands&permissions={BOT_PERMISSIONS.value}"
    )


def guild_problem(guild_id: int, joined: list[int]) -> str | None:
    """Explain why the configured guild is unusable, or None if it is fine."""
    if not guild_id:
        return None
    if guild_id not in joined:
        return (
            f"The bot user is not a member of guild {guild_id}. An install with only the "
            "applications.commands scope shows under Integrations but does not add the bot."
        )
    return None


def make_intents() -> discord.Intents:
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    intents.reactions = True
    return intents


class Vezina(commands.Bot):
    """The bot. Holds config and shared services (db, nhl) for cogs."""

    db: Database
    nhl: NHLClient

    def __init__(self, config: Config) -> None:
        super().__init__(command_prefix=commands.when_mentioned, intents=make_intents())
        self.config = config

    async def setup_hook(self) -> None:
        self.db = await Database.open(self.config.bot.db_path)
        self.nhl = NHLClient()
        for name in cog_modules():
            await self.load_extension(name)
            log.info("loaded cog %s", name)
        if self.config.bot.guild_id:
            guild = discord.Object(id=self.config.bot.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)

    async def on_ready(self) -> None:
        log.info("logged in as %s in %d guild(s)", self.user, len(self.guilds))
        if problem := guild_problem(self.config.bot.guild_id, [g.id for g in self.guilds]):
            log.error("%s Invite: %s", problem, invite_url(self.application_id))

    async def close(self) -> None:
        await super().close()
        if hasattr(self, "nhl"):
            await self.nhl.close()
        if hasattr(self, "db"):
            await self.db.close()
