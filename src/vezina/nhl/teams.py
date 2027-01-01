"""Static NHL team data. Abbreviations match the NHL API (`teamAbbrev`)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

LOGO_SOURCE = "https://www.footylogos.com/sports-assets/logos"


@dataclass(frozen=True)
class Team:
    abbrev: str
    name: str
    common_name: str
    division: str
    conference: str
    color: int  # primary colour, used for the team role
    nhl_id: int  # numeric NHL team id (stats API `id`, NHL.com `teamid-<n>` tag)

    @property
    def slug(self) -> str:
        """Channel-safe short name, e.g. 'maple-leafs'."""
        return self.common_name.lower().replace(" ", "-")

    @property
    def site(self) -> str:
        """The team's NHL.com path segment, e.g. 'mapleleafs' in nhl.com/mapleleafs."""
        return SITE_OVERRIDES.get(self.abbrev) or self.common_name.lower().replace(" ", "")

    @property
    def emoji_name(self) -> str:
        return f"nhl_{self.abbrev.lower()}"

    @property
    def logo_url(self) -> str:
        """The team's logo (SVG) on footylogos.com (scripts/fetch_logos.py)."""
        return f"{LOGO_SOURCE}/{self.logo_slug}/{self.logo_slug}-logo-footylogos.svg"

    @property
    def logo_slug(self) -> str:
        """The full name as footylogos.com spells it: 'montreal-canadiens',
        'st-louis-blues' (accents dropped, anything else a hyphen)."""
        plain = unicodedata.normalize("NFKD", self.name).encode("ascii", "ignore").decode()
        return re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")

    @property
    def rgb(self) -> tuple[int, int, int]:
        """The primary colour as (r, g, b)."""
        return (self.color >> 16) & 0xFF, (self.color >> 8) & 0xFF, self.color & 0xFF


SITE_OVERRIDES = {"UTA": "utah"}  # NHL.com team sites not named for the common name

_A, _M, _C, _P = "Atlantic", "Metropolitan", "Central", "Pacific"
_E, _W = "Eastern", "Western"

TEAMS: tuple[Team, ...] = (
    Team("BOS", "Boston Bruins", "Bruins", _A, _E, 0xFFB81C, 6),
    Team("BUF", "Buffalo Sabres", "Sabres", _A, _E, 0x003087, 7),
    Team("DET", "Detroit Red Wings", "Red Wings", _A, _E, 0xCE1126, 17),
    Team("FLA", "Florida Panthers", "Panthers", _A, _E, 0xC8102E, 13),
    Team("MTL", "Montréal Canadiens", "Canadiens", _A, _E, 0xAF1E2D, 8),
    Team("OTT", "Ottawa Senators", "Senators", _A, _E, 0xC52032, 9),
    Team("TBL", "Tampa Bay Lightning", "Lightning", _A, _E, 0x002868, 14),
    Team("TOR", "Toronto Maple Leafs", "Maple Leafs", _A, _E, 0x00205B, 10),
    Team("CAR", "Carolina Hurricanes", "Hurricanes", _M, _E, 0xCE1126, 12),
    Team("CBJ", "Columbus Blue Jackets", "Blue Jackets", _M, _E, 0x002654, 29),
    Team("NJD", "New Jersey Devils", "Devils", _M, _E, 0xCE1126, 1),
    Team("NYI", "New York Islanders", "Islanders", _M, _E, 0x00539B, 2),
    Team("NYR", "New York Rangers", "Rangers", _M, _E, 0x0038A8, 3),
    Team("PHI", "Philadelphia Flyers", "Flyers", _M, _E, 0xF74902, 4),
    Team("PIT", "Pittsburgh Penguins", "Penguins", _M, _E, 0xFCB514, 5),
    Team("WSH", "Washington Capitals", "Capitals", _M, _E, 0xC8102E, 15),
    Team("CHI", "Chicago Blackhawks", "Blackhawks", _C, _W, 0xCF0A2C, 16),
    Team("COL", "Colorado Avalanche", "Avalanche", _C, _W, 0x6F263D, 21),
    Team("DAL", "Dallas Stars", "Stars", _C, _W, 0x006847, 25),
    Team("MIN", "Minnesota Wild", "Wild", _C, _W, 0x154734, 30),
    Team("NSH", "Nashville Predators", "Predators", _C, _W, 0xFFB81C, 18),
    Team("STL", "St. Louis Blues", "Blues", _C, _W, 0x002F87, 19),
    Team("UTA", "Utah Mammoth", "Mammoth", _C, _W, 0x71AFE5, 68),
    Team("WPG", "Winnipeg Jets", "Jets", _C, _W, 0x041E42, 52),
    Team("ANA", "Anaheim Ducks", "Ducks", _P, _W, 0xF47A38, 24),
    Team("CGY", "Calgary Flames", "Flames", _P, _W, 0xC8102E, 20),
    Team("EDM", "Edmonton Oilers", "Oilers", _P, _W, 0xFF4C00, 22),
    Team("LAK", "Los Angeles Kings", "Kings", _P, _W, 0xA2AAAD, 26),
    Team("SEA", "Seattle Kraken", "Kraken", _P, _W, 0x99D9D9, 55),
    Team("SJS", "San Jose Sharks", "Sharks", _P, _W, 0x006D75, 28),
    Team("VAN", "Vancouver Canucks", "Canucks", _P, _W, 0x00205B, 23),
    Team("VGK", "Vegas Golden Knights", "Golden Knights", _P, _W, 0xB4975A, 54),
)

BY_ABBREV: dict[str, Team] = {t.abbrev: t for t in TEAMS}
BY_NHL_ID: dict[int, Team] = {t.nhl_id: t for t in TEAMS}
BY_NAME: dict[str, Team] = {t.name: t for t in TEAMS}  # the team role's name (/setup)
DIVISIONS: tuple[str, ...] = (_A, _M, _C, _P)
CONFERENCES: tuple[str, ...] = (_E, _W)

# Each team's arena city (the schedule names the arena, not its city; see
# games.sched_events.event_location).
HOME_CITY = {
    "ANA": "Anaheim, CA",
    "BOS": "Boston, MA",
    "BUF": "Buffalo, NY",
    "CAR": "Raleigh, NC",
    "CBJ": "Columbus, OH",
    "CGY": "Calgary, AB",
    "CHI": "Chicago, IL",
    "COL": "Denver, CO",
    "DAL": "Dallas, TX",
    "DET": "Detroit, MI",
    "EDM": "Edmonton, AB",
    "FLA": "Sunrise, FL",
    "LAK": "Los Angeles, CA",
    "MIN": "St. Paul, MN",
    "MTL": "Montréal, QC",
    "NJD": "Newark, NJ",
    "NSH": "Nashville, TN",
    "NYI": "Elmont, NY",
    "NYR": "New York, NY",
    "OTT": "Ottawa, ON",
    "PHI": "Philadelphia, PA",
    "PIT": "Pittsburgh, PA",
    "SEA": "Seattle, WA",
    "SJS": "San Jose, CA",
    "STL": "St. Louis, MO",
    "TBL": "Tampa, FL",
    "TOR": "Toronto, ON",
    "UTA": "Salt Lake City, UT",
    "VAN": "Vancouver, BC",
    "VGK": "Las Vegas, NV",
    "WPG": "Winnipeg, MB",
    "WSH": "Washington, DC",
}


def team(abbrev: str) -> Team:
    """Look up a team by NHL abbreviation (case-insensitive). Raises KeyError."""
    return BY_ABBREV[abbrev.upper()]


def find_team(text: str | None) -> Team | None:
    """A team from what a member typed: its abbreviation (any case), else the one
    team whose name or common name contains `text` ('chi', 'Blackhawks', 'leafs').
    None for no text, no match or an ambiguous one ('New York')."""
    text = (text or "").strip()
    if not text:
        return None
    if (found := BY_ABBREV.get(text.upper())) is not None:
        return found
    low = text.lower()
    matches = [t for t in TEAMS if low in t.name.lower() or low in t.common_name.lower()]
    return matches[0] if len(matches) == 1 else None
