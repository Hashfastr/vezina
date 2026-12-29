"""Every top-level slash command's visibility matches its tier (vezina.permissions),
so a new command can't ship visible to members who can't use it, and every
command of a gated tier checks that tier when run, subcommands included."""

import discord
from discord import app_commands

from tests.scripts import load_script
from vezina import permissions

# the command walk and permission checks commands.yml is written with
commands_yml = load_script("commands_yml")

EVERYONE = None
TIERS = {
    "setup": permissions.ADMIN,
    "setup-og": permissions.ADMIN,  # temporary (cogs.setup_og)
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
    "nextgame": EVERYONE,
    "tv": EVERYONE,  # listed everywhere, answers only in game channels
    "contract": EVERYONE,
    "period": EVERYONE,
    "score": EVERYONE,  # listed everywhere, answers only in game channels
    "updates": EVERYONE,  # listed everywhere, answers only in game channels
    "stocks": EVERYONE,
    "leaderboard": EVERYONE,
    "odds": EVERYONE,  # betting's: registered only with [parlays] enabled = true
    "props": EVERYONE,
    "bet": EVERYONE,
    "bets": EVERYONE,
    "bet-history": EVERYONE,
    "bet-void": permissions.MODERATOR,  # betting's too
    "bet-status": permissions.MODERATOR,
    "balance": EVERYONE,
    "newsfeed": EVERYONE,
    "swearers": EVERYONE,
    "feedback": EVERYONE,
    "report": EVERYONE,
}


def test_every_command_has_a_tier():
    assert set(commands_yml.top_level_commands()) == set(TIERS)


def test_stocks_offers_no_prices():
    """vezina-hvd: /stocks prices and /ticker are gone (#tickers, /stocks chart)."""
    stocks = commands_yml.top_level_commands()["stocks"]
    assert isinstance(stocks, app_commands.Group)
    assert "prices" not in [c.name for c in stocks.commands]


def test_exile_offers_add_and_list_only():
    """vezina-hvd: moderators let a member out by taking the Exiled role off."""
    exile = commands_yml.top_level_commands()["exile"]
    assert isinstance(exile, app_commands.Group)
    assert [c.name for c in exile.commands] == ["add", "list"]


def test_visibility_matches_the_tier():
    wrong = {
        name: command.default_permissions
        for name, command in commands_yml.top_level_commands().items()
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

    for name, command in commands_yml.top_level_commands().items():
        walk(name, command, None)
    return found


def test_the_exceptions_are_what_they_say():
    assert {TIERS[name] for name in BODY_AUTHORIZED} == {permissions.TEAM_MODERATOR}
    gated = {command.qualified_name: tier for _, command, tier in gated_commands()}
    assert {gated[name] for name in MODERATOR_LEVEL_IN_ADMIN_GROUPS} == {permissions.ADMIN}


async def test_every_gated_command_refuses_members_below_its_tier():
    """Visibility is only a convenience (an admin can re-scope it in
    Integrations): every subcommand of a moderator or admin command must check
    the tier itself (moderator_only / admin_only), or a new one ships open."""
    member = commands_yml.user_with(discord.Permissions.none())
    moderator = commands_yml.user_with(permissions.MODERATOR)  # Manage Server, not an admin
    open_to = []
    for top, command, tier in gated_commands():
        if top in BODY_AUTHORIZED:
            continue
        if not await commands_yml.refused(command, member):
            open_to.append(f"/{command.qualified_name}: members")
        admin_level = command.qualified_name not in MODERATOR_LEVEL_IN_ADMIN_GROUPS
        if (
            tier == permissions.ADMIN
            and admin_level
            and not await commands_yml.refused(command, moderator)
        ):
            open_to.append(f"/{command.qualified_name}: moderators")
    assert open_to == []


async def test_gated_commands_let_their_tier_through():
    """The other way round: the checks don't lock out the tier they are for."""
    admin = commands_yml.user_with(permissions.ADMIN)
    moderator = commands_yml.user_with(permissions.MODERATOR)
    locked = [
        f"/{command.qualified_name}"
        for top, command, tier in gated_commands()
        if top not in BODY_AUTHORIZED
        and await commands_yml.refused(command, admin if tier == permissions.ADMIN else moderator)
    ]
    assert locked == []
