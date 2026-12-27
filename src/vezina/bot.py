"""Bot construction: intents, shared services, and cog loading."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import pkgutil
import signal
from typing import Any, cast

import discord
from discord import app_commands
from discord.ext import commands

from vezina import cogs
from vezina.config import Config
from vezina.db import Database
from vezina.exile import store as exile_store
from vezina.moderation.linkbans import LinkBans
from vezina.modlog.journal import Journal, journal_path
from vezina.nhl.client import NHLClient
from vezina.odds import cache as odds_cache
from vezina.services.cooldowns import cooldown_text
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
    create_events=True,  # game events (cogs.game_events)
    manage_events=True,  # ... starting, editing and deleting them, and others' (cogs.event_perms)
    # never used: /setup denies it in overwrites (layout.spec), which Discord
    # allows only for permissions the bot holds
    use_external_apps=True,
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


def _payload_member(data: Any) -> tuple[int | None, set[int]]:
    """The interacting user's id and (in a guild) role ids, from the raw payload."""
    member = data.get("member") or {}
    user = member.get("user") or data.get("user") or {}
    uid = user.get("id")
    return (int(uid) if uid is not None else None), {int(r) for r in member.get("roles", ())}


# interaction types (Discord API): app command, autocomplete, modal submit
COMMAND, AUTOCOMPLETE, MODAL_SUBMIT = 2, 4, 5


def modal_path(modal: Any) -> str:
    return f"{type(modal).__module__}.{type(modal).__qualname__}"


def exile_allows(data: Any, modal: Any = None) -> bool:
    """Whether an exiled member's interaction may go ahead: a command in
    EXILE_COMMANDS (or its autocomplete), or submitting a modal of a type in
    EXILE_MODALS (`modal`: the open modal the submit answers, if any)."""
    kind, inner = data.get("type"), data.get("data") or {}
    if kind in (COMMAND, AUTOCOMPLETE):
        return inner.get("name") in EXILE_COMMANDS
    return kind == MODAL_SUBMIT and modal is not None and modal_path(modal) in EXILE_MODALS


class GuildTree(app_commands.CommandTree):
    """Refuses app commands from outside the configured guild (e.g. ones left over
    from an old global sync), and those an Exiled role holder may not run.
    Belt and braces: guard_interactions already drops both before the tree
    sees them (exile by the stored list as well as the role)."""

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
        if isinstance(error, app_commands.CommandOnCooldown):
            if not interaction.response.is_done():
                await _tell(interaction, cooldown_text(error))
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
# modals an exiled member may submit (module.qualname): the ones EXILE_COMMANDS open
EXILE_MODALS = frozenset({"vezina.cogs.feedback.FeedbackModal"})
EXILED_REFUSAL = "You're exiled: you can only send `/feedback` to the moderators."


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
    """`reply`, quietly giving up if the interaction is gone. A command deferred
    publicly that hasn't answered shows "thinking…" to everyone, and the first
    followup would fill that message (its ephemeral flag ignored): it is
    deleted first, so only the member sees `text`."""
    if interaction.response.type == discord.InteractionResponseType.deferred_channel_message:
        # ClientException: original_response needs a channel discord.py knows
        with contextlib.suppress(discord.HTTPException, discord.ClientException):
            original = await interaction.original_response()
            if original.flags.loading and not original.flags.ephemeral:
                await interaction.delete_original_response()
    try:
        await reply(interaction, text)
    except discord.HTTPException:  # token expired, interaction gone
        log.debug("could not tell the member a command failed", exc_info=True)


def _home_guild(client: Any) -> int:
    config = getattr(client, "config", None)
    return config.bot.guild_id if config is not None else 0


class Vezina(commands.Bot):
    """The bot. Holds config and shared services (db, odds_db, nhl, link_bans) for cogs."""

    db: Database
    # the disposable odds cache (vezina.odds), its own file: opened only with
    # [parlays] enabled (cogs.parlays is its one user), else None and no file
    odds_db: Database | None = None
    nhl: NHLClient
    link_bans: LinkBans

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
        self.interaction_tasks: set[asyncio.Task[None]] = set()  # see guard_interactions
        self.guard_interactions()

    def guard_interactions(self) -> None:
        """Drop every interaction (app command, autocomplete, button, select, modal)
        from outside the configured guild, DMs included, and every one from an
        exiled member that exile_allows doesn't (see admit_interaction).
        discord.py's INTERACTION_CREATE parser hands components and modals to
        the view store (persistent views, DynamicItems) and commands to the tree
        without going through Client.dispatch, so the filter wraps that parser:
        one place covers every cog. The exile list is checked in memory
        (exile.store.load_cache, run by setup_hook before the bot connects);
        only if it isn't loaded is the database read, from a task."""
        parsers = self._connection.parsers
        original = parsers["INTERACTION_CREATE"]

        def parse_interaction_create(data: Any) -> None:
            if not interaction_allowed(self.config.bot.guild_id, _payload_guild_id(data)):
                log.debug("dropping interaction from guild %s", _payload_guild_id(data))
                return
            exiled = self.exiled_in_memory(data)
            if exiled is None:  # list not loaded yet
                self.spawn(self.check_then_admit(data, original))
            else:
                self.admit_interaction(data, original, exiled)

        parsers["INTERACTION_CREATE"] = parse_interaction_create

    def spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self.interaction_tasks.add(task)  # held until done: the loop keeps weak refs
        task.add_done_callback(self.interaction_tasks.discard)

    def admit_interaction(self, data: Any, parse: Any, exiled: bool) -> None:
        """Hand `data` to discord.py's parser, unless an exiled member sent it and
        exile_allows doesn't let it through: then answer with EXILED_REFUSAL.
        Exiled means on the stored list (exile.store, so taking the Exiled role
        off by hand opens nothing) or holding the Exiled role. A parser error
        is logged, not raised into the gateway."""
        if not exiled or exile_allows(data, self.open_modal(data)):
            try:
                parse(data)
            except Exception:
                log.exception("handling interaction %s failed", data.get("id"))
            return
        log.debug("dropping interaction %s from an exiled member", data.get("id"))
        if data.get("type") != AUTOCOMPLETE:
            self.spawn(self.refuse_exiled(data))

    async def check_then_admit(self, data: Any, parse: Any) -> None:
        """admit_interaction after reading the exile list from the database (it
        isn't in memory yet). If that read fails the interaction is dropped: an
        exiled member must never get through."""
        try:
            exiled = await self.sent_by_exiled(data)
        except Exception:
            log.warning(
                "exile check failed; dropping interaction %s", data.get("id"), exc_info=True
            )
            return
        self.admit_interaction(data, parse, exiled)

    async def refuse_exiled(self, data: Any) -> None:
        try:
            interaction = discord.Interaction(data=data, state=self._connection)
            await interaction.response.send_message(EXILED_REFUSAL, ephemeral=True)
        except discord.HTTPException:
            log.debug("could not tell an exiled member no", exc_info=True)
        except Exception:
            log.exception("refusing interaction %s failed", data.get("id"))

    def holds_exiled_role(self, data: Any, role_ids: set[int]) -> bool:
        guild = self.get_guild(_payload_guild_id(data) or 0)
        role = discord.utils.get(guild.roles, name=self.config.roles.exiled) if guild else None
        return role is not None and role.id in role_ids

    def exiled_in_memory(self, data: Any) -> bool | None:
        """Whether the sender is exiled, without a database read; None while the
        exile list isn't in memory (and they don't hold the Exiled role)."""
        user_id, role_ids = _payload_member(data)
        if user_id is None:
            return False
        if self.holds_exiled_role(data, role_ids):
            return True
        db = getattr(self, "db", None)  # set by setup_hook
        return exile_store.cached_is_exiled(db, user_id) if db is not None else None

    async def sent_by_exiled(self, data: Any) -> bool:
        user_id, role_ids = _payload_member(data)
        if user_id is None:
            return False
        if self.holds_exiled_role(data, role_ids):
            return True
        return await exile_store.is_exiled(self.db, user_id)

    def open_modal(self, data: Any) -> Any:
        """The open modal a modal submit answers (discord.py's view store), or None."""
        if data.get("type") != MODAL_SUBMIT:
            return None
        modals = getattr(getattr(self._connection, "_view_store", None), "_modals", {})
        return modals.get((data.get("data") or {}).get("custom_id"))

    async def setup_hook(self) -> None:
        self.db = await Database.open(self.config.bot.db_path)
        if self.config.parlays.enabled:
            self.odds_db = await odds_cache.open_cache(odds_cache.cache_path(self.config))
        await exile_store.load_cache(self.db)  # before the gate admits anything
        self.nhl = NHLClient()
        # before the cogs: moderation checks every message against it
        self.link_bans = LinkBans(skip_domains=self.config.virustotal.skip_domains)
        await self.link_bans.load(self.db)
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
        if self.odds_db is not None:
            await self.odds_db.close()


def bot_of(interaction: discord.Interaction) -> Vezina:
    """The running Vezina bot behind an interaction (typed; discord.py says Client)."""
    return cast(Vezina, interaction.client)


# podman and systemd stop the bot with one of these (compose.yaml, deploy/vezina.service)
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


async def serve(bot: commands.Bot, token: str) -> None:
    """Run `bot` until SIGTERM or SIGINT, then close it cleanly.

    discord.py's `Client.run` only handles Ctrl-C: SIGTERM would end the
    process without `close()` (and as a container's PID 1, Python ignores it
    until podman kills it). Either signal here cancels this task, so `async with
    bot` runs `close()`: every cog_unload (LinkScanner saves its VirusTotal
    queue), then the gateway, the NHL client and the database. A signal while
    closing is only logged: the stop timeout bounds it."""
    loop = asyncio.get_running_loop()
    main = cast("asyncio.Task[None]", asyncio.current_task())  # set: we run in a task
    received: list[str] = []

    def stop(name: str) -> None:
        if received or bot.is_closed():
            log.info("%s received: already shutting down", name)
            return
        received.append(name)
        log.info("%s received: shutting down", name)
        main.cancel()

    for sig in STOP_SIGNALS:
        loop.add_signal_handler(sig, stop, sig.name)
    try:
        async with bot:
            await bot.start(token)
    except asyncio.CancelledError:
        if not received:
            raise
        main.uncancel()  # our own stop: a clean exit, not a cancelled run
    finally:
        for sig in STOP_SIGNALS:
            loop.remove_signal_handler(sig)
