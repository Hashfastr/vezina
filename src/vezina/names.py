"""Canonical names for categories and channels, shared by every feature.

Features look channels up by these names, so renaming happens here only.
"""

from __future__ import annotations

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

# Channels
WELCOME = "welcome"
ANNOUNCEMENTS = "announcements"
RULES = "rules"
HELP = "help"
TEAM_SELECT = "team-select"
STANDINGS = "standings"
NEWS_FEED = "news-feed"
MOD_REPORTS = "mod-reports"
MOD_APPROVALS = "mod-approvals"
SKRUM = "skrum"
GAME_SIM = "game-sim"
STOCKS_CHAT = "stocks-chat"
TICKERS = "tickers"

GENERAL = "general"
SERIOUS = "serious"
MEMES = "memes"
FREAKY_MEMES = "freaky-memes"
FOOD = "food"
OTHER_SPORTS = "other-sports"
GAMING = "gaming"
HOBBIES = "hobbies"
US_POLITICS = "us-politics"
CA_POLITICS = "ca-politics"
WOMEN_IN_HOCKEY = "women-in-hockey"
VOICE_CHANNELS = ("vc-chat-1", "vc-chat-2", "gaming-1", "gaming-2")

TEAM_CHANNEL_SUFFIXES = ("general", "memes", "feed")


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
