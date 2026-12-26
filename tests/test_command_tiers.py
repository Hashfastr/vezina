"""Every top-level slash command's visibility matches its tier (vezina.permissions),
so a new command can't ship visible to members who can't use it, and every
command of a gated tier checks that tier when run, subcommands included."""

import importlib
import inspect
import pkgutil
from types import SimpleNamespace

import discord
from discord import app_commands
from discord.ext import commands

from tests.fakes import fake_interaction
from vezina import cogs, permissions
from vezina.config import Config

EVERYONE = None
TIERS = {
    "setup": permissions.ADMIN,
    "cutover": permissions.ADMIN,  # registered only with [bot] setup = true
    "exile": permissions.MODERATOR,
    "wordlist": permissions.MODERATOR,
    "links": permissions.MODERATOR,
    "post": permissions.MODERATOR,
    "feed": permissions.MODERATOR,
    "refresh": permissions.MODERATOR,
    "debug": permissions.MODERATOR,  # registered only with [bot] debug = true
    "change-log": permissions.MODERATOR,
    "gamesim": permissions.MODERATOR,  # registered only with [bot] debug = true
    "skrum": permissions.MODERATOR,
    "teammod": permissions.MODERATOR,
    "team": permissions.TEAM_MODERATOR,
    "teamgif": permissions.TEAM_MODERATOR,
    "nominate": EVERYONE,
    "gifs": EVERYONE,
    "schedule": EVERYONE,
    "contract": EVERYONE,
    "period": EVERYONE,
    "stocks": EVERYONE,
    # its void and status subcommands are moderator_only (Discord has no
    # per-subcommand visibility): members see them but are refused
    "parlay": EVERYONE,
    "balance": EVERYONE,
    "newsfeed": EVERYONE,
    "swearers": EVERYONE,
    "feedback": EVERYONE,
}


def top_level_commands() -> dict[str, app_commands.Command | app_commands.Group]:
    found = {}
    for info in pkgutil.iter_modules(cogs.__path__):
        module = importlib.import_module(f"{cogs.__name__}.{info.name}")
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, commands.Cog) and cls.__module__ == module.__name__:
                for command in cls.__cog_app_commands__:
                    found[command.name] = command
    return found


def test_every_command_has_a_tier():
    assert set(top_level_commands()) == set(TIERS)


def test_stocks_offers_no_prices():
    """vezina-hvd: /stocks prices and /ticker are gone (#tickers, /stocks chart)."""
    stocks = top_level_commands()["stocks"]
    assert isinstance(stocks, app_commands.Group)
    assert "prices" not in [c.name for c in stocks.commands]


def test_exile_offers_add_and_list_only():
    """vezina-hvd: moderators let a member out by taking the Exiled role off."""
    exile = top_level_commands()["exile"]
    assert isinstance(exile, app_commands.Group)
    assert [c.name for c in exile.commands] == ["add", "list"]


def test_visibility_matches_the_tier():
    wrong = {
        name: command.default_permissions
        for name, command in top_level_commands().items()
        if command.default_permissions != TIERS[name]
    }
    assert wrong == {}


# --- every gated command checks its tier when run (vezina-9nf.63) --------------

# Their visibility (Manage Messages) is per team category, so each subcommand
# authorizes in its body instead: the team of the channel it runs in.
BODY_AUTHORIZED = {"team", "teamgif"}
# Moderator-level subcommands of a group only admins see (Discord has no
# per-subcommand visibility): moderators run them once shown the group.
MODERATOR_LEVEL_IN_ADMIN_GROUPS = {"cutover plan", "cutover unmap-role", "cutover swears"}


def gated_commands() -> list[tuple[str, app_commands.Command, discord.Permissions]]:
    """(top-level name, runnable command, visibility tier) of every command whose
    visibility is restricted, group subcommands included (they inherit it)."""
    found = []

    def walk(top: str, command, tier) -> None:
        tier = command.default_permissions or tier
        if isinstance(command, app_commands.Group):
            for sub in command.commands:
                walk(top, sub, tier)
        elif tier is not None:
            found.append((top, command, tier))

    for name, command in top_level_commands().items():
        walk(name, command, None)
    return found


async def refused(command: app_commands.Command, user: SimpleNamespace) -> bool:
    """Whether `command`'s checks stop `user` (as Discord runs them, in order)."""
    interaction = fake_interaction(
        user=user,
        client=SimpleNamespace(config=Config()),
        permissions=user.guild_permissions,
    )
    for check in command.checks:
        try:
            if not await discord.utils.maybe_coroutine(check, interaction):
                return True
        except app_commands.CheckFailure:
            return True
    return False


def user_with(permissions: discord.Permissions) -> SimpleNamespace:
    """A member with these server permissions and no roles; not the owner."""
    return SimpleNamespace(
        id=5, roles=[], guild_permissions=permissions, guild=SimpleNamespace(owner_id=1)
    )


def test_the_exceptions_are_what_they_say():
    assert {TIERS[name] for name in BODY_AUTHORIZED} == {permissions.TEAM_MODERATOR}
    gated = {command.qualified_name: tier for _, command, tier in gated_commands()}
    assert {gated[name] for name in MODERATOR_LEVEL_IN_ADMIN_GROUPS} == {permissions.ADMIN}


async def test_every_gated_command_refuses_members_below_its_tier():
    """Visibility is only a convenience (an admin can re-scope it in
    Integrations): every subcommand of a moderator or admin command must check
    the tier itself (moderator_only / admin_only), or a new one ships open."""
    member = user_with(discord.Permissions.none())
    moderator = user_with(permissions.MODERATOR)  # Manage Server, not an admin
    open_to = []
    for top, command, tier in gated_commands():
        if top in BODY_AUTHORIZED:
            continue
        if not await refused(command, member):
            open_to.append(f"/{command.qualified_name}: members")
        admin_level = command.qualified_name not in MODERATOR_LEVEL_IN_ADMIN_GROUPS
        if tier == permissions.ADMIN and admin_level and not await refused(command, moderator):
            open_to.append(f"/{command.qualified_name}: moderators")
    assert open_to == []


async def test_gated_commands_let_their_tier_through():
    """The other way round: the checks don't lock out the tier they are for."""
    admin = user_with(permissions.ADMIN)
    moderator = user_with(permissions.MODERATOR)
    locked = [
        f"/{command.qualified_name}"
        for top, command, tier in gated_commands()
        if top not in BODY_AUTHORIZED
        and await refused(command, admin if tier == permissions.ADMIN else moderator)
    ]
    assert locked == []
