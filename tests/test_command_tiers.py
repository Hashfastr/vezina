"""Every top-level slash command's visibility matches its tier (vezina.permissions),
so a new command can't ship visible to members who can't use it."""

import importlib
import inspect
import pkgutil

from discord import app_commands
from discord.ext import commands

from vezina import cogs, permissions

EVERYONE = None
TIERS = {
    "setup": permissions.ADMIN,
    "role-order": permissions.ADMIN,
    "cutover": permissions.ADMIN,
    "exile": permissions.MODERATOR,
    "wordlist": permissions.MODERATOR,
    "linkban": permissions.MODERATOR,
    "post": permissions.MODERATOR,
    "feed": permissions.MODERATOR,
    "refresh": permissions.MODERATOR,
    "fix-roles": permissions.MODERATOR,
    "change-log": permissions.MODERATOR,
    "standings": permissions.MODERATOR,
    "game": permissions.MODERATOR,
    "archive": permissions.MODERATOR,
    "gamesim": permissions.MODERATOR,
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
    "ticker": EVERYONE,
    "gender-request": EVERYONE,
    "newsfeed": EVERYONE,
    "women-in-hockey": EVERYONE,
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


def test_visibility_matches_the_tier():
    wrong = {
        name: command.default_permissions
        for name, command in top_level_commands().items()
        if command.default_permissions != TIERS[name]
    }
    assert wrong == {}
