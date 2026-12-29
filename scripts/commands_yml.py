"""Write commands.yml: every slash command and who may run it, and the text macros.

Usage (from the checkout): uv run python scripts/commands_yml.py

Read from the cogs' app commands. "admin" lists what a member without
permissions can't run (a comment says who can), "public" the rest; the
permission checks run as Discord runs them. "macros" lists the !words of
vezina.macros.table. tests/scripts/test_commands_yml.py
fails while commands.yml is stale: rerun this after changing a command.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import pkgutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from vezina import cogs, permissions
from vezina.cogs.links import MENU_NAME
from vezina.config import Config
from vezina.macros.table import MACROS
from vezina.services.cooldowns import COOLDOWN_SECONDS

OUTPUT = Path(__file__).resolve().parents[1] / "commands.yml"
HEADER = (
    "---",
    "# yamllint disable rule:line-length",
    "# Vezina commands (generated from the cogs' app commands and the macro table).",
    "# admin: commands a plain member can't run (comment = who can); public: everyone.",
    "# macros: a member's message starting with one of these words (any case; the rest of",
    f"# the message is ignored) runs it; one macro per member every {COOLDOWN_SECONDS:g} s.",
)
TIER_NAMES = {
    permissions.ADMIN: "admins",
    permissions.MODERATOR: "moderators",
    permissions.TEAM_MODERATOR: "team moderators",
}
# commands their cog adds only with a config flag on
BETTING = "[parlays] enabled = true"
REGISTERED_ONLY_WITH = {
    "balance": BETTING,
    "bet": BETTING,
    "bet-history": BETTING,
    "bet-status": BETTING,
    "bet-void": BETTING,
    "bets": BETTING,
    "cutover": "[bot] setup = true",
    "debug": "[bot] debug = true",
    "gamesim": "[bot] debug = true",
    "odds": BETTING,
    "props": BETTING,
    MENU_NAME: "[links] enabled = true",
}
# the message menu (cogs.links), the one app command outside __cog_app_commands__
MENU_DESCRIPTION = (
    "Message menu (Apps): delete a link-fixer repost; the original poster, "
    "or anyone who can manage messages there"
)

Leaf = tuple[list[str], app_commands.Command, discord.Permissions | None]


def top_level_commands() -> dict[str, app_commands.Command | app_commands.Group]:
    """Every cog module's top-level slash commands, by name."""
    found = {}
    for info in pkgutil.iter_modules(cogs.__path__):
        module = importlib.import_module(f"{cogs.__name__}.{info.name}")
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, commands.Cog) and cls.__module__ == module.__name__:
                for command in cls.__cog_app_commands__:
                    found[command.name] = command
    return found


def user_with(perms: discord.Permissions) -> SimpleNamespace:
    """A member with these server permissions and no roles; not the owner."""
    return SimpleNamespace(
        id=5, roles=[], guild_permissions=perms, guild=SimpleNamespace(owner_id=1)
    )


async def _ignore(*args: Any, **kwargs: Any) -> None:
    return None


async def refused(
    command: app_commands.Command, user: Any, *, skip_unrunnable: bool = False
) -> bool:
    """Whether `command`'s checks stop `user` (as Discord runs them, in order).
    With `skip_unrunnable`, a check this stand-in interaction can't run (a
    cooldown reads when the interaction was created) is skipped, not raised."""
    interaction: Any = SimpleNamespace(
        user=user,
        permissions=user.guild_permissions,
        client=SimpleNamespace(config=Config()),
        response=SimpleNamespace(send_message=_ignore),
    )
    for check in command.checks:
        try:
            if not await discord.utils.maybe_coroutine(check, interaction):
                return True
        except app_commands.CheckFailure:
            return True
        except AttributeError:
            if not skip_unrunnable:
                raise
    return False


async def sides(top_level: dict[str, Any]) -> dict[str, dict[str, list[Leaf]]]:
    """{"admin" | "public": {top-level name: its runnable leaves}}, by name."""
    member = user_with(discord.Permissions.none())
    by_side: dict[str, dict[str, list[Leaf]]] = {"admin": {}, "public": {}}

    async def walk(top: str, path: list[str], command: Any, tier: Any) -> None:
        tier = command.default_permissions or tier  # subcommands inherit it
        if isinstance(command, app_commands.Group):
            for sub in command.commands:
                await walk(top, [*path, sub.name], sub, tier)
            return
        if tier is None and await refused(command, member, skip_unrunnable=True):
            tier = permissions.MODERATOR  # a moderator_only subcommand of a public group
        by_side["public" if tier is None else "admin"].setdefault(top, []).append(
            (path, command, tier)
        )

    for name, command in sorted(top_level.items()):
        await walk(name, [], command, None)
    return by_side


async def render() -> str:
    """commands.yml's text."""
    top_level = top_level_commands()
    unknown = REGISTERED_ONLY_WITH.keys() - {*top_level, MENU_NAME}
    if unknown:
        raise ValueError(f"REGISTERED_ONLY_WITH names no command: {sorted(unknown)}")
    lines = [*HEADER, ""]
    for side, tops in (await sides(top_level)).items():
        lines.append(f"{side}:")
        for top, leaves in tops.items():
            notes = []
            if side == "admin":
                tiers = {TIER_NAMES[tier] for *_, tier in leaves if tier is not None}
                notes.append(", ".join(sorted(tiers)))
            if top in REGISTERED_ONLY_WITH:
                notes.append(f"only registered when {REGISTERED_ONLY_WITH[top]}")
            comment = f"  # {'; '.join(notes)}" if notes else ""
            if len(leaves) == 1 and not leaves[0][0]:  # a command, not a group
                lines.append(f"  {top}: {_quoted(leaves[0][1].description)}{comment}")
                continue
            lines.append(f"  {top}:{comment}")
            for path, command, _ in leaves:
                lines.append(f"    {' '.join(path)}: {_quoted(command.description)}")
        if side == "public":
            note = f"  # only registered when {REGISTERED_ONLY_WITH[MENU_NAME]}"
            lines.append(f"  {_quoted(MENU_NAME)}: {_quoted(MENU_DESCRIPTION)}{note}")
        lines.append("")
    lines.extend(macro_lines())
    return "\n".join(lines).rstrip() + "\n"


def macro_lines() -> list[str]:
    """The macros section: each word and what it does, in the table's order."""
    lines = ["macros:"]
    for macro in MACROS:
        note = f"  # only when {BETTING}" if macro.betting else ""
        for word in macro.words:
            lines.append(f"  {_quoted(word)}: {_quoted(macro.description)}{note}")
    return lines


def _quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def main() -> None:
    OUTPUT.write_text(asyncio.run(render()))
    print(f"wrote {OUTPUT}")


if __name__ == "__main__":
    main()
