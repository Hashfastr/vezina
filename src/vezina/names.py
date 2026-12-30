"""Canonical names for categories and channels, shared by every feature.

Features look channels up by these names, so renaming happens here only.
"""

from __future__ import annotations

import re

from vezina.nhl.teams import Team

# Categories
INFORMATION = "Information"
GAMES = "Games"
HOCKEY = "Hockey"
COMMUNITY = "Community"
VOICE = "Voice"
STAFF = "Staff"
ARCHIVE = "Archive"
STOCKS = "The Big Payday"  # the stocks and betting category (was "Stocks")
OTHER_SPORTS_CATEGORY = "Other Sports"
EXILE_CATEGORY = "Exile"
# Old channels an earlier /cutover set aside (mods only, never pruned): "Legacy", "Legacy 2", ...
LEGACY = "Legacy"

# Channels
WELCOME = "welcome"
ANNOUNCEMENTS = "announcements"
RULES = "rules"
TEAM_SELECT = "team-select"
ROLE_SELECT = "role-select"  # opt-in roles by reaction (cogs.role_select)
NEWS = "news"  # the opt-in NHL news channel ([roles] news, /newsfeed)
STANDINGS = "standings"
MOD_REPORTS = "mod-reports"
MOD_APPROVALS = "mod-approvals"
MODERATORS = "moderators"
MOD_LOG = "mod-log"
FEEDBACK = "feedback"
EXILE = "exile"
SKRUM = "skrum"
GAME_SIM = "game-sim"
THE_BOOKS = "the-books"
TICKERS = "tickers"
BOARDING = "boarding"  # the starboard
SWEAR_JAR = "swear-jar"

GENERAL = "hockey-general"
SERIOUS = "serious"
MEMES = "memes"
FREAKY_MEMES = "freaky-memes"
FOOD = "food"
OTHER_SPORTS = "other-sports"
FOOTBALL = "football"
SOCCER = "soccer"
F1 = "f1"
PLANES = "planes"
GAMING = "gaming"
HOBBIES = "hobbies"
# only the OG Blackjack role (and moderators) may see and join these (layout.spec)
OG_VOICE_CHANNELS = ("freaks-1", "freaks-2")
VOICE_CHANNELS = ("vc-chat-1", "vc-chat-2", "gaming-1", "gaming-2", *OG_VOICE_CHANNELS)

# A renamed channel's or category's former names: /setup renames one still under
# one of them in place (layout.spec ChannelSpec/CategorySpec.former_names), and
# until it has, services.guild.live_text_channel finds a channel by them and
# cogs.channel_guides.layout_channel a category.
FORMER_NAMES: dict[str, tuple[str, ...]] = {
    STOCKS: ("Stocks",),
    THE_BOOKS: ("stocks-chat",),
    NEWS: ("news-feed",),
}

# Categories the layout dropped (1.2): /setup deletes each one once nothing is
# left in it (layout.reconcile.DeleteCategory), never one still holding a channel.
ROLES_CATEGORY = "Roles"  # #team-select and #role-select moved to Information
NEWS_CATEGORY = "News"  # #news-feed became #news in Information
SPECIAL_ZONES = "Special Zones"
RETIRED_CATEGORIES = (ROLES_CATEGORY, NEWS_CATEGORY, SPECIAL_ZONES)

# Text channels the layout dropped, by the category they were in: /setup archives
# each one still there (layout.reconcile.ArchiveChannel), never a namesake elsewhere.
HELP = "help"  # members use /feedback and /report (content/rules.md)
US_POLITICS = "us-politics"
CA_POLITICS = "ca-politics"
WOMEN_IN_HOCKEY = "women-in-hockey"
RETIRED_CHANNELS: dict[str, tuple[str, ...]] = {
    INFORMATION: (HELP,),
    SPECIAL_ZONES: (US_POLITICS, CA_POLITICS, WOMEN_IN_HOCKEY),
    # the text channel each voice channel had beside it: 'gaming-1' -> 'gaming-1-text'
    VOICE: tuple(f"{voice}-text" for voice in VOICE_CHANNELS),
}


TEAM_CHANNEL_SUFFIXES = ("general", "memes", "feed")


def is_legacy_category(name: str) -> bool:
    """'Legacy', 'Legacy 2', ...: where an earlier /cutover parked the server's old channels."""
    return name == LEGACY or (name.startswith(f"{LEGACY} ") and name[len(LEGACY) + 1 :].isdigit())


def is_parked_category(name: str | None) -> bool:
    """Archive or a Legacy category: channels there are set aside, not live."""
    return name is not None and (name == ARCHIVE or is_legacy_category(name))


def team_category(team: Team) -> str:
    return team.name


def team_channel(team: Team, suffix: str) -> str:
    """e.g. team_channel(TOR, 'general') -> 'maple-leafs-general'."""
    if suffix not in TEAM_CHANNEL_SUFFIXES:
        raise ValueError(f"unknown team channel suffix: {suffix}")
    return f"{team.slug}-{suffix}"


def game_channel(away: str, home: str) -> str:
    """Game channel name; the second team is the home team: 'edm-at-car'."""
    return f"{away.lower()}-at-{home.lower()}"


_GAME_CHANNEL = re.compile(r"[a-z]{3}-at-[a-z]{3}")


def is_game_channel(name: str) -> bool:
    """True for a name `game_channel` makes from two team abbreviations."""
    return _GAME_CHANNEL.fullmatch(name) is not None
