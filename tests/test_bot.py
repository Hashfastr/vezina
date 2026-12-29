import asyncio
import contextlib
import logging
import os
import signal
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from tests.fakes import fake_guild, fake_interaction, fake_member, not_found
from vezina.bot import (
    CHECK_FAILED,
    COMMAND_FAILED,
    STOP_SIGNALS,
    Vezina,
    cog_modules,
    make_intents,
    serve,
)
from vezina.config import BotConfig, Config, ParlaysConfig, WebConfig


def test_intents():
    i = make_intents()
    assert i.members and i.message_content and i.reactions and i.guilds


def test_bot_holds_config():
    cfg = Config()
    assert Vezina(cfg).config is cfg


def test_cog_modules_are_namespaced():
    assert all(m.startswith("vezina.cogs.") for m in cog_modules())


def test_invite_url_has_bot_scope():
    from vezina.bot import invite_url

    url = invite_url(123)
    assert "client_id=123" in url and "scope=bot+applications.commands" in url


def test_guild_problem():
    from vezina.bot import guild_problem

    assert guild_problem(0, []) is None
    assert guild_problem(5, [5, 6]) is None
    problem = guild_problem(5, [6])
    assert problem is not None and "not a member" in problem


def test_invite_is_least_privilege():
    import discord

    from vezina.bot import BOT_PERMISSIONS, invite_url

    assert not BOT_PERMISSIONS.administrator
    assert f"permissions={BOT_PERMISSIONS.value}" in invite_url(1)
    assert discord.Permissions(manage_roles=True, manage_webhooks=True) <= BOT_PERMISSIONS
    assert BOT_PERMISSIONS.move_members  # exile drops members from voice
    # game events, and deleting events non-moderators add (cogs.event_perms)
    assert BOT_PERMISSIONS.create_events and BOT_PERMISSIONS.manage_events


def test_bot_permissions_cover_every_layout_overwrite_flag():
    """Discord lets the bot set only permissions it holds in an overwrite: a
    fresh invite must hold every flag the layout allows or denies."""
    from vezina.bot import BOT_PERMISSIONS
    from vezina.config import Config
    from vezina.layout.materialize import granted_flags
    from vezina.layout.spec import build_spec, overwrites

    spec = build_spec(Config())
    used = {
        flag
        for cat in spec.categories
        for access in (cat.access, *(cat.channel_access(c) for c in cat.channels))
        for allow, deny in overwrites(access, spec.role_names).values()
        for flag in allow | deny
    }
    assert "use_external_apps" in used and BOT_PERMISSIONS.use_external_apps
    # thread creation, denied in read-only channels, comes from @everyone by
    # default; where it doesn't, /setup leaves it out and says so
    assert used - granted_flags(BOT_PERMISSIONS) == {
        "create_public_threads",
        "create_private_threads",
    }


def _bot(guild_id=5):
    from vezina.bot import Vezina
    from vezina.config import BotConfig, Config

    return Vezina(Config(bot=BotConfig(guild_id=guild_id)))


def test_dispatch_drops_events_from_other_guilds(monkeypatch):
    from types import SimpleNamespace

    from discord.ext import commands

    seen = []
    monkeypatch.setattr(commands.Bot, "dispatch", lambda self, name, *a, **k: seen.append(name))
    bot = _bot()
    bot.dispatch("raw_reaction_add", SimpleNamespace(guild_id=6))
    bot.dispatch("message", SimpleNamespace(guild=SimpleNamespace(id=6)))
    assert seen == []
    bot.dispatch("raw_reaction_add", SimpleNamespace(guild_id=5))
    bot.dispatch("message", SimpleNamespace(guild=None))  # DMs pass
    bot.dispatch("ready")
    bot.dispatch("guild_join", SimpleNamespace(id=6))
    assert seen == ["raw_reaction_add", "message", "ready", "guild_join"]


async def test_leaves_other_guilds_only_once_home_is_confirmed(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    bot = _bot()
    other: Any = SimpleNamespace(id=6, name="x", leave=AsyncMock())  # duck-typed Guild
    monkeypatch.setattr(type(bot), "get_guild", lambda self, gid: None)
    await bot.on_guild_join(other)
    other.leave.assert_not_awaited()  # guild_id may be wrong: don't walk out
    monkeypatch.setattr(type(bot), "get_guild", lambda self, gid: SimpleNamespace(id=gid))
    await bot.on_guild_join(other)
    other.leave.assert_awaited_once()


async def test_interactions_from_other_guilds_and_dms_never_reach_tree_or_views(db):
    """Components and modals go straight from the INTERACTION_CREATE parser to the
    view store (no Client.dispatch), so the guard must wrap that parser."""
    import asyncio

    bot = _bot()
    bot.db = db
    parsers = bot._connection.parsers
    assert parsers["INTERACTION_CREATE"] != bot._connection.parse_interaction_create  # installed
    seen = []
    parsers["INTERACTION_CREATE"] = seen.append  # stands in for discord.py's parser
    bot.guard_interactions()
    parse = parsers["INTERACTION_CREATE"]
    button = {"type": 3, "data": {"custom_id": "gender:approve:1", "component_type": 2}}
    modal = {"type": 5, "data": {"custom_id": "m", "components": []}}
    command = {"type": 2, "data": {"name": "teammod"}}
    for payload in (button, modal, command):
        parse(payload)  # DM
        parse({**payload, "guild_id": "6"})
    assert seen == []
    parse({**button, "guild_id": "5"})
    await asyncio.gather(*bot.interaction_tasks)
    assert seen == [{**button, "guild_id": "5"}]


async def test_tree_interaction_check_is_guild_locked():
    from types import SimpleNamespace

    bot = _bot()
    check = bot.tree.interaction_check
    inter: Any = SimpleNamespace(guild_id=5)  # duck-typed Interaction
    assert await check(inter)
    inter.guild_id = 6
    assert not await check(inter)
    inter.guild_id = None  # DM
    assert not await check(inter)


def test_interaction_allowed():
    from vezina.bot import interaction_allowed

    assert interaction_allowed(5, 5)
    assert not interaction_allowed(5, 6) and not interaction_allowed(5, None)
    assert interaction_allowed(0, None)  # no guild configured: nothing to lock to


async def test_on_ready_leaves_guilds_joined_while_offline(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    bot = _bot()
    home = SimpleNamespace(id=5, name="home", leave=AsyncMock())
    other = SimpleNamespace(id=6, name="x", leave=AsyncMock())
    monkeypatch.setattr(type(bot), "guilds", property(lambda self: [home, other]))
    monkeypatch.setattr(type(bot), "get_guild", lambda self, gid: home if gid == 5 else None)
    await bot.on_ready()
    other.leave.assert_awaited_once()
    home.leave.assert_not_awaited()


async def test_on_ready_only_logs_foreign_guilds_when_home_missing(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    bot = _bot()
    other = SimpleNamespace(id=6, name="x", leave=AsyncMock())
    monkeypatch.setattr(type(bot), "guilds", property(lambda self: [other]))
    monkeypatch.setattr(type(bot), "get_guild", lambda self, gid: None)
    await bot.on_ready()  # guild_id may be wrong: don't walk out
    other.leave.assert_not_awaited()


async def test_setup_hook_survives_sync_403(monkeypatch, tmp_path, caplog):
    from unittest.mock import AsyncMock, MagicMock

    import discord

    from vezina.bot import Vezina
    from vezina.config import BotConfig, Config

    bot = Vezina(Config(bot=BotConfig(guild_id=5, db_path=str(tmp_path / "v.sqlite3"))))
    monkeypatch.setattr("vezina.bot.cog_modules", lambda: [])
    forbidden = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Access")
    monkeypatch.setattr(bot.tree, "sync", AsyncMock(side_effect=forbidden))
    try:
        await bot.setup_hook()  # must not raise
        # the exile list is in memory before the gate admits anything
        from vezina.exile import store as exile_store

        assert exile_store.cached_is_exiled(bot.db, 1) is False
        # [parlays] enabled is false by default: no odds cache, not even its file
        assert bot.odds_db is None
        assert not (tmp_path / "odds.sqlite3").exists()
    finally:
        await bot.db.close()
        await bot.nhl.close()
    assert "not a member of guild 5" in caplog.text and "oauth2/authorize" in caplog.text


async def test_setup_hook_opens_the_odds_cache_only_with_parlays_enabled(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from vezina.bot import Vezina
    from vezina.config import BotConfig, Config, ParlaysConfig

    bot = Vezina(
        Config(
            bot=BotConfig(db_path=str(tmp_path / "v.sqlite3")),
            parlays=ParlaysConfig(enabled=True),
        )
    )
    monkeypatch.setattr("vezina.bot.cog_modules", lambda: [])
    monkeypatch.setattr(bot.tree, "sync", AsyncMock())
    await bot.setup_hook()
    try:
        # the odds cache opens beside the database, in its own file
        assert (tmp_path / "odds.sqlite3").is_file()
        assert bot.odds_db is not None
        assert await bot.odds_db.fetchone("SELECT 1 FROM odds_events") is None
    finally:
        await bot.db.close()
        await bot.nhl.close()
        if bot.odds_db is not None:
            await bot.odds_db.close()


# ---- every cog loaded as setup_hook loads them (vezina-e8e.1) -------------------


@contextlib.contextmanager
def fresh_cog_modules():
    """No cog module imported, as in a fresh process; the test modules' copies
    are put back after. load_extension puts a new copy of each cog module in
    sys.modules, and an import between cog modules sets a vezina.cogs attribute."""
    import vezina.cogs as package

    modules = {k: m for k, m in sys.modules.items() if k.startswith("vezina.cogs.")}
    attributes = {k: v for k, v in vars(package).items() if isinstance(v, ModuleType)}

    def forget() -> None:
        for key in [k for k in sys.modules if k.startswith("vezina.cogs.")]:
            del sys.modules[key]
        for key in [k for k, v in vars(package).items() if isinstance(v, ModuleType)]:
            delattr(package, key)

    forget()
    try:
        yield
    finally:
        forget()
        sys.modules.update(modules)
        for key, module in attributes.items():
            setattr(package, key, module)


@pytest.fixture
async def loaded_bot(tmp_path):
    """A Vezina whose setup_hook loaded every cog module, with /cutover, /debug
    and parlays on."""
    config = Config(
        bot=BotConfig(db_path=str(tmp_path / "v.sqlite3"), setup=True, debug=True),
        parlays=ParlaysConfig(enabled=True),
    )
    with fresh_cog_modules():
        async with Vezina(config) as bot:
            await bot.setup_hook()
            yield bot


# A cog module loaded before another cog's module holds a copy of that module
# imported for it, whose classes are not the loaded cog's (cutover sorts before
# swearjar, debug and parlays before moderation and stocks): services.cogs.


async def test_cutover_swears_finds_the_loaded_swear_jar(loaded_bot):
    jar: Any = loaded_bot.get_cog("SwearJar")
    jar.start_backfill = AsyncMock()
    cutover: Any = loaded_bot.get_cog("Cutover")
    inter = fake_interaction(client=loaded_bot)
    await cutover.swears.callback(cutover, inter)
    jar.start_backfill.assert_awaited_once_with(inter)
    assert inter.sent == []  # not "The swear jar isn't loaded."


async def test_debug_wipe_user_finds_the_loaded_moderation_cog(loaded_bot):
    moderation: Any = loaded_bot.get_cog("Moderation")
    moderation.drop_link_checks = AsyncMock()
    debug: Any = loaded_bot.get_cog("Debug")
    inter = fake_interaction(user=fake_member(9), guild=fake_guild(), client=loaded_bot)
    gone = SimpleNamespace(id=500, bot=False, mention="<@500>")
    await debug.wipe_user.callback(debug, inter, gone)
    moderation.drop_link_checks.assert_awaited_once_with(500)  # their queued link checks
    assert inter.sent[-1][0].startswith("Wiped <@500>: not in the server.")


async def test_balance_finds_the_loaded_stocks_cog(loaded_bot):
    from vezina.onboarding import store as profiles

    await profiles.assume_defaults(loaded_bot.db, 1)
    await profiles.complete_onboarding(loaded_bot.db, 1)
    stocks: Any = loaded_bot.get_cog("Stocks")
    stocks.current_prices = AsyncMock(return_value={})  # the standings when none is stored
    parlays: Any = loaded_bot.get_cog("Parlays")
    user = SimpleNamespace(id=1, display_name="m", mention="<@1>")
    inter = fake_interaction(user=user, client=loaded_bot)
    await parlays.balance.callback(parlays, inter)
    stocks.current_prices.assert_awaited_once_with()
    assert inter.sent[-1][1]["embed"].title == "Your balance"


def test_bot_paces_requests_by_retry_after():
    bot = Vezina(Config())
    trace = bot.http.http_trace
    assert trace is not None and bot.pacer.on_request_start in trace.on_request_start


def _interaction(done: bool) -> Any:
    return fake_interaction(
        done=done, command=SimpleNamespace(name="x", _has_any_error_handlers=lambda: False)
    )


async def test_failed_command_is_logged_and_answered(caplog):
    bot = _bot()
    error = app_commands.AppCommandError("boom")
    fresh = _interaction(done=False)
    await bot.tree.on_error(fresh, error)
    fresh.response.send_message.assert_awaited_once_with(COMMAND_FAILED, ephemeral=True)
    assert "Ignoring exception in command 'x'" in caplog.text
    deferred = _interaction(done=True)  # "thinking…" until a followup arrives
    await bot.tree.on_error(deferred, error)
    deferred.followup.send.assert_awaited_once_with(COMMAND_FAILED, ephemeral=True)


async def test_failed_check_is_answered_once_and_not_logged(caplog):
    bot = _bot()
    refused = _interaction(done=True)  # moderator_only already replied
    await bot.tree.on_error(refused, app_commands.CheckFailure())
    refused.followup.send.assert_not_awaited()
    silent = _interaction(done=False)  # e.g. has_permissions on /setup
    await bot.tree.on_error(silent, app_commands.MissingPermissions(["administrator"]))
    silent.response.send_message.assert_awaited_once_with(CHECK_FAILED, ephemeral=True)
    assert "Ignoring exception" not in caplog.text


async def test_answering_a_failed_command_survives_an_expired_interaction():
    bot = _bot()
    gone = _interaction(done=True)
    gone.followup.send = AsyncMock(side_effect=not_found())
    await bot.tree.on_error(gone, app_commands.AppCommandError("boom"))  # must not raise


@pytest.mark.parametrize(
    ("flags", "deleted"),
    [
        (discord.MessageFlags(loading=True), True),  # "thinking…", shown to everyone
        (discord.MessageFlags(loading=True, ephemeral=True), False),  # a private defer
        (discord.MessageFlags(), False),  # answered already: the answer stays
        (None, False),  # the lookup failed: answer anyway
        ("unknown channel", False),  # discord.py lacks the channel: answer anyway
    ],
)
async def test_a_failed_command_deferred_publicly_answers_only_the_member(flags, deleted):
    """The first followup would fill a public "thinking…" message, its ephemeral
    flag ignored: that message is deleted first, so only the member sees it."""
    bot = _bot()
    failed = _interaction(done=False)
    await failed.response.defer(thinking=True)
    failures = {None: not_found(), "unknown channel": discord.ClientException("no channel")}
    failed.original_response = AsyncMock(
        return_value=SimpleNamespace(flags=flags),
        side_effect=failures.get(flags) if not isinstance(flags, discord.MessageFlags) else None,
    )
    failed.delete_original_response = AsyncMock()
    await bot.tree.on_error(failed, app_commands.AppCommandError("boom"))
    assert failed.delete_original_response.await_count == int(deleted)
    failed.followup.send.assert_awaited_once_with(COMMAND_FAILED, ephemeral=True)


async def test_commands_with_their_own_error_handler_are_left_alone():
    bot = _bot()
    handled = _interaction(done=False)
    handled.command = SimpleNamespace(name="x", _has_any_error_handlers=lambda: True)
    await bot.tree.on_error(handled, app_commands.AppCommandError("boom"))
    handled.response.send_message.assert_not_awaited()


def test_exiled_members_may_only_send_feedback():
    from types import SimpleNamespace

    from vezina.bot import exiled_from
    from vezina.config import Config

    cfg = Config()
    exiled = SimpleNamespace(roles=[SimpleNamespace(name="Exiled")])
    plain = SimpleNamespace(roles=[SimpleNamespace(name="Boston Bruins")])

    def inter(user, name):
        return SimpleNamespace(user=user, command=SimpleNamespace(qualified_name=name))

    assert exiled_from(cfg, inter(exiled, "stocks buy"))
    assert not exiled_from(cfg, inter(exiled, "feedback"))
    assert not exiled_from(cfg, inter(plain, "stocks buy"))
    assert not exiled_from(None, inter(exiled, "stocks buy"))
    assert not exiled_from(cfg, SimpleNamespace(user=exiled, command=None))  # buttons, modals


# --- exile gate on every interaction (vezina-5p9) ----------------------------


def _member_payload(kind: int, data: dict, *, user_id: int = 42, roles=()) -> dict:
    """A raw INTERACTION_CREATE payload from a member of guild 5."""
    user = {"id": str(user_id), "username": "x", "discriminator": "0", "avatar": None}
    return {
        "id": "900",
        "application_id": "1",
        "type": kind,
        "token": "tok",
        "version": 1,
        "guild_id": "5",
        "attachment_size_limit": 8_000_000,
        "member": {
            "user": user,
            "roles": [str(r) for r in roles],
            "joined_at": "2024-01-01T00:00:00+00:00",
            "deaf": False,
            "mute": False,
            "flags": 0,
        },
        "data": data,
    }


async def _guarded(db, monkeypatch):
    """A bot whose INTERACTION_CREATE parser is a recorder behind the guard, and
    whose refusals are recorded instead of sent to Discord."""
    import asyncio

    import discord

    bot = _bot()
    bot.db = db
    seen: list = []
    refused: list = []
    bot._connection.parsers["INTERACTION_CREATE"] = seen.append
    bot.guard_interactions()
    parse = bot._connection.parsers["INTERACTION_CREATE"]

    async def send_message(self, content=None, **kwargs):
        refused.append((content, kwargs))

    monkeypatch.setattr(discord.InteractionResponse, "send_message", send_message)
    # not logged in: discord.Interaction would build the bot's own Member
    monkeypatch.setattr(discord.Guild, "me", property(lambda self: object()))

    async def run(payload):
        parse(payload)
        await asyncio.gather(*bot.interaction_tasks)

    return bot, run, seen, refused


ONBOARDING_START = {"custom_id": "onboarding:start", "component_type": 2}


async def test_exiled_members_interactions_never_reach_tree_or_views(db, monkeypatch):
    """Exile is checked against the stored list for every interaction kind, so a
    persistent onboarding button can't hand an exiled member roles."""
    from vezina.bot import EXILED_REFUSAL
    from vezina.exile import store as exile_store

    _, run, seen, refused = await _guarded(db, monkeypatch)
    await exile_store.add(db, 42, "", None)
    blocked = [
        _member_payload(3, ONBOARDING_START),  # persistent view button
        _member_payload(3, {"custom_id": "gender:approve:1", "component_type": 2}),  # Dynamic
        _member_payload(3, {"custom_id": "pick", "component_type": 3, "values": ["a"]}),  # select
        _member_payload(5, {"custom_id": "m", "components": []}),  # modal
        _member_payload(2, {"id": "7", "name": "newsfeed", "type": 1}),  # slash command
        _member_payload(4, {"id": "7", "name": "stocks", "type": 1}),  # autocomplete
    ]
    for payload in blocked:
        await run(payload)
    assert seen == []
    assert [text for text, _ in refused] == [EXILED_REFUSAL] * 5  # autocomplete: no answer
    assert all(kw["ephemeral"] for _, kw in refused)

    feedback = _member_payload(2, {"id": "8", "name": "feedback", "type": 1})
    await run(feedback)
    assert seen == [feedback]  # what exile allows still works

    other = _member_payload(3, ONBOARDING_START, user_id=43)
    await run(other)
    assert seen == [feedback, other]  # everyone else is untouched


async def test_exiled_member_may_submit_only_the_feedback_modal(db, monkeypatch):
    from vezina.cogs.feedback import FeedbackModal
    from vezina.exile import store as exile_store

    bot, run, seen, refused = await _guarded(db, monkeypatch)
    await exile_store.add(db, 42, "", None)
    store = bot._connection._view_store
    feedback = FeedbackModal(cog=None)  # type: ignore[arg-type]
    store.add_view(feedback)
    submit = _member_payload(5, {"custom_id": feedback.custom_id, "components": []})
    await run(submit)
    assert seen == [submit] and refused == []


async def test_taking_the_exiled_role_off_by_hand_opens_nothing(db, monkeypatch):
    """The stored list decides, not the role: a member listed but without the
    Exiled role is still refused; holding the role alone refuses too."""
    from types import SimpleNamespace

    from vezina.exile import store as exile_store

    bot, run, seen, refused = await _guarded(db, monkeypatch)
    await exile_store.add(db, 42, "", None)
    await run(_member_payload(3, ONBOARDING_START, roles=()))
    assert seen == [] and len(refused) == 1

    exiled_role = SimpleNamespace(id=77, name=bot.config.roles.exiled)
    monkeypatch.setattr(
        type(bot), "get_guild", lambda self, gid: SimpleNamespace(roles=[exiled_role])
    )
    await run(_member_payload(3, ONBOARDING_START, user_id=43, roles=[77]))  # not listed
    assert seen == [] and len(refused) == 2


async def test_exile_check_failure_drops_the_interaction(db, monkeypatch, caplog):
    """Only before the list is in memory: the database read fails, the
    interaction is dropped (fail closed) and that is logged as a warning."""
    import logging

    _, run, seen, refused = await _guarded(db, monkeypatch)
    await db.close()  # the check can't read the list
    await run(_member_payload(3, ONBOARDING_START))
    assert seen == [] and refused == []
    failed = [r for r in caplog.records if "exile check failed" in r.getMessage()]
    assert [r.levelno for r in failed] == [logging.WARNING]


async def test_exile_gate_reads_the_list_from_memory_once_loaded(db, monkeypatch):
    """Once exile.store.load_cache ran (setup_hook), the gate decides synchronously
    without the database, and /exile add/remove (store.add/remove) keep it current."""
    from vezina.exile import store as exile_store

    bot, run, seen, refused = await _guarded(db, monkeypatch)
    await exile_store.add(db, 42, "", None)
    await exile_store.load_cache(db)
    await exile_store.add(db, 44, "", None)
    await exile_store.remove(db, 42)
    parse = bot._connection.parsers["INTERACTION_CREATE"]

    async def read_refused(*_args, **_kwargs):
        raise AssertionError("the gate read the database")

    monkeypatch.setattr(exile_store, "is_exiled", read_refused)
    welcome = _member_payload(3, ONBOARDING_START)
    parse(welcome)  # 42 was let out
    assert seen == [welcome] and not bot.interaction_tasks  # parsed at once, no task
    await run(_member_payload(3, ONBOARDING_START, user_id=44))
    assert seen == [welcome] and len(refused) == 1


async def test_a_failing_interaction_parser_is_logged_not_raised(db, monkeypatch, caplog):
    from vezina.exile import store as exile_store

    bot = _bot()
    bot.db = db
    await exile_store.load_cache(db)

    def broken(_data):
        raise RuntimeError("boom")

    bot._connection.parsers["INTERACTION_CREATE"] = broken
    bot.guard_interactions()
    bot._connection.parsers["INTERACTION_CREATE"](_member_payload(3, ONBOARDING_START))
    assert "handling interaction 900 failed" in caplog.text and "boom" in caplog.text


def test_exile_modals_name_real_classes():
    """EXILE_MODALS holds dotted paths: a rename must not silently lock exiled
    members out of /feedback."""
    from vezina.bot import EXILE_MODALS, modal_path
    from vezina.cogs.feedback import FeedbackModal

    assert modal_path(FeedbackModal(cog=None)) in EXILE_MODALS  # type: ignore[arg-type]


@contextlib.contextmanager
def _signals_caught():
    """Fallback handlers while a test signals its own process: if serve() didn't
    install its own, SIGTERM would kill pytest and SIGINT stop it."""
    stray: list[int] = []
    previous = {s: signal.signal(s, lambda num, _frame: stray.append(num)) for s in STOP_SIGNALS}
    try:
        yield stray
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)


async def test_sigterm_closes_the_bot_after_unloading_its_cogs(monkeypatch, caplog):
    """podman and systemd stop the bot with SIGTERM/SIGINT: close() must run, so
    every cog_unload does (LinkScanner saves its VirusTotal queue), while the
    bot is still connected. A second signal while closing changes nothing."""
    bot = Vezina(Config())
    unloaded: list[bool] = []

    class Probe(commands.Cog):
        async def cog_unload(self) -> None:
            os.kill(os.getpid(), signal.SIGINT)  # impatient operator
            await asyncio.sleep(0.05)
            unloaded.append(bot.is_closed())

    connected = asyncio.Event()

    async def start(token: str, *, reconnect: bool = True) -> None:
        await bot.add_cog(Probe())
        connected.set()
        await asyncio.Event().wait()  # online until stopped

    monkeypatch.setattr(bot, "start", start)
    with caplog.at_level(logging.INFO, logger="vezina.bot"), _signals_caught() as stray:
        task = asyncio.create_task(serve(bot, "token"))
        await connected.wait()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, 5)  # returns: a clean stop isn't an error
    assert stray == []
    assert unloaded == [False]  # cogs unloaded first, the gateway closed after
    assert bot.is_closed()
    assert "SIGTERM received: shutting down" in caplog.text
    assert "SIGINT received: already shutting down" in caplog.text


async def test_a_failed_start_is_raised_and_still_closes(monkeypatch):
    bot = Vezina(Config())

    async def start(token: str, *, reconnect: bool = True) -> None:
        raise discord.LoginFailure("bad token")

    monkeypatch.setattr(bot, "start", start)
    with _signals_caught(), pytest.raises(discord.LoginFailure):
        await serve(bot, "token")
    assert bot.is_closed()


def test_main_makes_files_owner_only_then_serves(monkeypatch):
    """The container has no UMask=0077 like the systemd unit: the database,
    modlog.jsonl and evidence ZIPs hold private data."""
    import vezina.__main__ as entry

    calls: list[tuple[Any, ...]] = []

    def umask(mask: int) -> int:
        calls.append(("umask", oct(mask)))
        return 0o022

    def load_config(path: str) -> Config:
        calls.append(("config", path))
        return Config(token="t", web=WebConfig(public_url="https://bets.example.com"))

    async def fake_serve(bot: Any, token: str) -> None:
        calls.append(("serve", type(bot).__name__, token))

    monkeypatch.setattr(entry.os, "umask", umask)
    monkeypatch.setattr(entry, "load_config", load_config)
    # the logs hide the bet page's tokens
    monkeypatch.setattr(
        entry.logs, "configure", lambda level, public_url: calls.append(("logs", public_url))
    )
    monkeypatch.setattr(entry, "serve", fake_serve)
    monkeypatch.setattr(entry.sys, "argv", ["vezina", "c.toml"])
    entry.main()
    assert calls == [
        ("umask", "0o77"),
        ("config", "c.toml"),
        ("logs", "https://bets.example.com"),
        ("serve", "Vezina", "t"),
    ]
