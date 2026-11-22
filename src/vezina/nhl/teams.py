"""Static NHL team data. Abbreviations match the NHL API (`teamAbbrev`)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Team:
    abbrev: str
    name: str
    common_name: str
    division: str
    conference: str
    color: int  # primary colour, used for the team role

    @property
    def slug(self) -> str:
        """Channel-safe short name, e.g. 'maple-leafs'."""
        return self.common_name.lower().replace(" ", "-")

    @property
    def emoji_name(self) -> str:
        return f"nhl_{self.abbrev.lower()}"

    @property
    def logo_url(self) -> str:
        return f"https://assets.nhle.com/logos/nhl/svg/{self.abbrev}_light.svg"


_A, _M, _C, _P = "Atlantic", "Metropolitan", "Central", "Pacific"
_E, _W = "Eastern", "Western"

TEAMS: tuple[Team, ...] = (
    Team("BOS", "Boston Bruins", "Bruins", _A, _E, 0xFFB81C),
    Team("BUF", "Buffalo Sabres", "Sabres", _A, _E, 0x003087),
    Team("DET", "Detroit Red Wings", "Red Wings", _A, _E, 0xCE1126),
    Team("FLA", "Florida Panthers", "Panthers", _A, _E, 0xC8102E),
    Team("MTL", "Montréal Canadiens", "Canadiens", _A, _E, 0xAF1E2D),
    Team("OTT", "Ottawa Senators", "Senators", _A, _E, 0xC52032),
    Team("TBL", "Tampa Bay Lightning", "Lightning", _A, _E, 0x002868),
    Team("TOR", "Toronto Maple Leafs", "Maple Leafs", _A, _E, 0x00205B),
    Team("CAR", "Carolina Hurricanes", "Hurricanes", _M, _E, 0xCE1126),
    Team("CBJ", "Columbus Blue Jackets", "Blue Jackets", _M, _E, 0x002654),
    Team("NJD", "New Jersey Devils", "Devils", _M, _E, 0xCE1126),
    Team("NYI", "New York Islanders", "Islanders", _M, _E, 0x00539B),
    Team("NYR", "New York Rangers", "Rangers", _M, _E, 0x0038A8),
    Team("PHI", "Philadelphia Flyers", "Flyers", _M, _E, 0xF74902),
    Team("PIT", "Pittsburgh Penguins", "Penguins", _M, _E, 0xFCB514),
    Team("WSH", "Washington Capitals", "Capitals", _M, _E, 0xC8102E),
    Team("CHI", "Chicago Blackhawks", "Blackhawks", _C, _W, 0xCF0A2C),
    Team("COL", "Colorado Avalanche", "Avalanche", _C, _W, 0x6F263D),
    Team("DAL", "Dallas Stars", "Stars", _C, _W, 0x006847),
    Team("MIN", "Minnesota Wild", "Wild", _C, _W, 0x154734),
    Team("NSH", "Nashville Predators", "Predators", _C, _W, 0xFFB81C),
    Team("STL", "St. Louis Blues", "Blues", _C, _W, 0x002F87),
    Team("UTA", "Utah Mammoth", "Mammoth", _C, _W, 0x71AFE5),
    Team("WPG", "Winnipeg Jets", "Jets", _C, _W, 0x041E42),
    Team("ANA", "Anaheim Ducks", "Ducks", _P, _W, 0xF47A38),
    Team("CGY", "Calgary Flames", "Flames", _P, _W, 0xC8102E),
    Team("EDM", "Edmonton Oilers", "Oilers", _P, _W, 0xFF4C00),
    Team("LAK", "Los Angeles Kings", "Kings", _P, _W, 0xA2AAAD),
    Team("SEA", "Seattle Kraken", "Kraken", _P, _W, 0x99D9D9),
    Team("SJS", "San Jose Sharks", "Sharks", _P, _W, 0x006D75),
    Team("VAN", "Vancouver Canucks", "Canucks", _P, _W, 0x00205B),
    Team("VGK", "Vegas Golden Knights", "Golden Knights", _P, _W, 0xB4975A),
)

BY_ABBREV: dict[str, Team] = {t.abbrev: t for t in TEAMS}
DIVISIONS: tuple[str, ...] = (_A, _M, _C, _P)
CONFERENCES: tuple[str, ...] = (_E, _W)


def team(abbrev: str) -> Team:
    """Look up a team by NHL abbreviation (case-insensitive). Raises KeyError."""
    return BY_ABBREV[abbrev.upper()]


def by_division(division: str) -> list[Team]:
    return [t for t in TEAMS if t.division == division]


def by_conference(conference: str) -> list[Team]:
    return [t for t in TEAMS if t.conference == conference]
