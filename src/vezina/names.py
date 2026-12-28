"""Canonical names for categories and channels, shared by every feature.

Features look channels up by these names, so renaming happens here only.
"""

from __future__ import annotations

import re

from vezina.nhl.teams import Team

# Categories
INFORMATION = "Information"
ROLES = "Roles"
GAMES = "Games"
HOCKEY = "Hockey"
COMMUNITY = "Community"
SPECIAL_ZONES = "Special Zones"
VOICE = "Voice"
NEWS = "News"
STAFF = "Staff"
ARCHIVE = "Archive"
STOCKS = "Stocks"
OTHER_SPORTS_CATEGORY = "Other Sports"
EXILE_CATEGORY = "Exile"
# Old channels an earlier /cutover set aside (mods only, never pruned): "Legacy", "Legacy 2", ...
LEGACY = "Legacy"

# Channels
WELCOME = "welcome"
ANNOUNCEMENTS = "announcements"
RULES = "rules"
HELP = "help"
TEAM_SELECT = "team-select"
ROLE_SELECT = "role-select"  # opt-in roles by reaction (cogs.role_select)
STANDINGS = "standings"
NEWS_FEED = "news-feed"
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
WOMEN_IN_HOCKEY = "women-in-hockey"
VOICE_CHANNELS = ("vc-chat-1", "vc-chat-2", "gaming-1", "gaming-2", "freaks-1", "freaks-2")

# A renamed channel's former names: /setup renames a channel still under one of
# them in place (layout.spec ChannelSpec.former_names), and until it has,
# services.guild.live_text_channel finds the channel by them.
FORMER_NAMES: dict[str, tuple[str, ...]] = {THE_BOOKS: ("stocks-chat",)}


def voice_text(voice: str) -> str:
    """The text channel beside a voice channel: 'gaming-1' -> 'gaming-1-text'."""
    return f"{voice}-text"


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
