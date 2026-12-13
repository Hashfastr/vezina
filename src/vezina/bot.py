"""Bot construction: intents, shared services, and cog loading."""

from __future__ import annotations

import logging
import pkgutil
from typing import Any, cast

import discord
from discord import app_commands
from discord.ext import commands

from vezina import cogs
from vezina.config import Config
from vezina.db import Database
from vezina.modlog.journal import Journal, journal_path
from vezina.nhl.client import NHLClient
from vezina.services.quiet_deletes import QuietDeletes
from vezina.services.ratelimit import RetryAfterPacer
from vezina.services.replies import reply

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
    move_members=True,  # exile disconnects members from voice
    ban_members=True,
    view_audit_log=True,  # #mod-log: who banned, timed out, deleted, renamed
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


def event_guild_id(args: tuple[Any, ...]) -> int | None:
    """The guild an event belongs to (payload.guild_id, obj.guild.id), or None."""
    for arg in args:
        gid = getattr(arg, "guild_id", None)
        if isinstance(gid, int):
            return gid
        gid = getattr(getattr(arg, "guild", None), "id", None)
        if isinstance(gid, int):
            return gid
    return None


def interaction_allowed(home_guild_id: int, interaction_guild_id: int | None) -> bool:
    """Only interactions from the configured guild are handled; DMs and other
    guilds are dropped (no home guild configured: nothing is filtered)."""
    return not home_guild_id or interaction_guild_id == home_guild_id


def _payload_guild_id(data: Any) -> int | None:
    gid = data.get("guild_id") if isinstance(data, dict) else None
    return int(gid) if gid is not None else None


class GuildTree(app_commands.CommandTree):
    """Refuses app commands from outside the configured guild (e.g. ones left over
    from an old global sync). Belt and braces: guard_interactions already drops
    those before the tree sees them."""

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        if not interaction_allowed(_home_guild(self.client), interaction.guild_id):
            return False
        return not exiled_from(getattr(self.client, "config", None), interaction)

    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError, /
    ) -> None:
        """Answer a command that failed, so the member isn't left with "thinking…"
        or "The application did not respond". A failed check is not logged:
        `moderator_only` has already said why; other checks get a short refusal.
        A command with its own error handler (or its cog's) answers for itself."""
        command = interaction.command
        if command is not None and command._has_any_error_handlers():
            return
        if isinstance(error, app_commands.CheckFailure):
            if not interaction.response.is_done():
                await _tell(interaction, CHECK_FAILED)
            return
        await super().on_error(interaction, error)  # logs the traceback
        await _tell(interaction, COMMAND_FAILED)


CHECK_FAILED = "You can't use that command here."
# what an exiled member may still run (cogs.exile): telling the moderators
EXILE_COMMANDS = frozenset({"feedback"})


def exiled_from(config: Any, interaction: Any) -> bool:
    """Whether an exiled member (holding the Exiled role) runs a command other
    than EXILE_COMMANDS: they would otherwise post polls, trade or join roles
    from #exile."""
    command = getattr(interaction, "command", None)
    if config is None or command is None:
        return False
    name = getattr(command, "qualified_name", "").split(" ")[0]
    if name in EXILE_COMMANDS:
        return False
    roles = getattr(interaction.user, "roles", ())
    return any(getattr(r, "name", None) == config.roles.exiled for r in roles)


COMMAND_FAILED = "Something went wrong running that command; it has been logged."


async def _tell(interaction: discord.Interaction, text: str) -> None:
    """`reply`, quietly giving up if the interaction is gone."""
    try:
        await reply(interaction, text)
    except discord.HTTPException:  # token expired, interaction gone
        log.debug("could not tell the member a command failed", exc_info=True)


def _home_guild(client: Any) -> int:
    config = getattr(client, "config", None)
    return config.bot.guild_id if config is not None else 0


class Vezina(commands.Bot):
    """The bot. Holds config and shared services (db, nhl) for cogs."""

    db: Database
    nhl: NHLClient

    def __init__(self, config: Config) -> None:
        pacer = RetryAfterPacer()
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=make_intents(),
            # default for every send: never @everyone/@here or role pings unless a
            # send asks for them (report pings name the moderator role explicitly)
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
            tree_cls=GuildTree,
            # hold routes a 429 hit until its Retry-After passes, and space them after
            http_trace=pacer.trace_config(),
            # #mod-log shows a deleted message's text only if it is still cached
            max_messages=10_000,
        )
        self.pacer = pacer
        self.config = config
        self.journal = Journal(journal_path(config))  # see vezina.modlog
        self.quiet_deletes = QuietDeletes()
        self.guard_interactions()

    def guard_interactions(self) -> None:
        """Drop every interaction (app command, autocomplete, button, select, modal)
        from outside the configured guild, DMs included. discord.py's
        INTERACTION_CREATE parser hands components and modals to the view store
        (persistent views, DynamicItems) and commands to the tree without going
        through Client.dispatch, so the filter wraps that parser: one place
        covers every cog."""
        parsers = self._connection.parsers
        original = parsers["INTERACTION_CREATE"]

        def parse_interaction_create(data: Any) -> None:
            if not interaction_allowed(self.config.bot.guild_id, _payload_guild_id(data)):
                log.debug("dropping interaction from guild %s", _payload_guild_id(data))
                return
            original(data)

        parsers["INTERACTION_CREATE"] = parse_interaction_create

    async def setup_hook(self) -> None:
        self.db = await Database.open(self.config.bot.db_path)
        self.nhl = NHLClient()
        for name in cog_modules():
            await self.load_extension(name)
            log.info("loaded cog %s", name)
        if self.config.bot.guild_id:
            guild = discord.Object(id=self.config.bot.guild_id)
            self.tree.copy_global_to(guild=guild)
            try:
                await self.tree.sync(guild=guild)
            except discord.Forbidden:
                # not in the guild (yet): stay up and say how to fix it instead of
                # crash-looping under systemd; on_ready repeats the hint
                problem = guild_problem(guild.id, [])
                log.error(
                    "could not register slash commands in guild %s (403). %s Invite: %s",
                    guild.id,
                    problem,
                    invite_url(self.application_id),
                )
        else:
            log.warning("no guild_id configured: slash commands are not registered anywhere")

    def dispatch(self, event_name: str, /, *args: Any, **kwargs: Any) -> None:
        """Drop events from any guild but the configured one. The database and kv
        store are shared, so a listener running in another server (reactions,
        messages, member updates) could otherwise change this server's data."""
        gid = self.config.bot.guild_id
        if gid and event_name != "guild_join":
            other = event_guild_id(args)
            if other is not None and other != gid:
                return
        super().dispatch(event_name, *args, **kwargs)

    async def on_ready(self) -> None:
        log.info("logged in as %s in %d guild(s)", self.user, len(self.guilds))
        gid = self.config.bot.guild_id
        if problem := guild_problem(gid, [g.id for g in self.guilds]):
            log.error("%s Invite: %s", problem, invite_url(self.application_id))
        home_confirmed = bool(gid) and self.get_guild(gid) is not None
        for guild in self.guilds:
            if gid and guild.id != gid:
                await self._leave_foreign(guild, home_confirmed, "joined while offline")

    async def on_guild_join(self, guild: discord.Guild) -> None:
        """Leave servers the bot was added to besides the configured one, but only
        once the configured guild is confirmed (a wrong guild_id must not make the
        bot walk out of the real server)."""
        gid = self.config.bot.guild_id
        if gid and guild.id != gid:
            await self._leave_foreign(guild, self.get_guild(gid) is not None, "added while running")

    async def _leave_foreign(self, guild: discord.Guild, home_confirmed: bool, how: str) -> None:
        """Leave a guild that isn't the configured one, but only once the configured
        guild is confirmed; otherwise just log (its events are ignored anyway)."""
        if not home_confirmed:
            log.warning("ignoring guild %s (%s): not the configured guild", guild.name, guild.id)
            return
        log.warning(
            "leaving guild %s (%s), %s: not the configured guild", guild.name, guild.id, how
        )
        try:
            await guild.leave()
        except discord.HTTPException:
            log.exception("leaving guild %s failed", guild.id)

    async def close(self) -> None:
        await super().close()
        if hasattr(self, "nhl"):
            await self.nhl.close()
        if hasattr(self, "db"):
            await self.db.close()


def bot_of(interaction: discord.Interaction) -> Vezina:
    """The running Vezina bot behind an interaction (typed; discord.py says Client)."""
    return cast(Vezina, interaction.client)
