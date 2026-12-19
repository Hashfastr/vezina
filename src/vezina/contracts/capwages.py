"""Player contracts from CapWages (https://capwages.com). Pure.

CapWages serves each player as JSON at /api/players/<slug>. A slug is the
player's name in lower case ASCII with every other character run a hyphen
("J.T. Miller" -> "j-t-miller", "Ryan O'Reilly" -> "ryan-o-reilly"). Players
sharing a name get "-1", "-2", ... in the order CapWages added them, so the
right one is found by comparing the record's NHL id (`slug_candidates`, then
vezina.contracts.client). PuckPedia, Spotrac and CapWages' own pages sit
behind bot challenges; this JSON is open.

Money in the JSON is text ("$7,850,000"); `money` reads it, `short_money`
writes it compactly ("$7.85M").
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Any

SITE = "https://capwages.com"
MAX_SUFFIX = 3  # name-1 .. name-3: more same-named players than that is unheard of


def slugify(name: str) -> str:
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def slug_bases(first_names: list[str] | tuple[str, ...], last: str) -> list[str]:
    """The base slug for each way of writing the first name, once each."""
    return list(dict.fromkeys(s for f in first_names if (s := slugify(f"{f} {last}"))))


def suffixed(base: str) -> list[str]:
    """`base`, then the slugs of later same-named players."""
    return [base, *(f"{base}-{i}" for i in range(1, MAX_SUFFIX + 1))]


def page_url(slug: str) -> str:
    return f"{SITE}/players/{slug}"


def current_season(today: date) -> str:
    """The league year `today` is in: '2026-27' from July 1, 2026 (contracts
    run by league year, which starts July 1)."""
    start = today.year if today.month >= 7 else today.year - 1
    return f"{start}-{(start + 1) % 100:02d}"


def money(text: Any) -> int | None:
    """'$7,850,000' -> 7850000; None for blanks and anything unreadable."""
    if isinstance(text, int | float):
        return int(text)
    digits = re.sub(r"[^0-9.]", "", str(text or ""))
    try:
        return int(float(digits)) if digits else None
    except ValueError:
        return None


def short_money(amount: int | None) -> str:
    """7850000 -> '$7.85M', 15925000 -> '$15.93M', 916667 -> '$917K', 0/None -> '-'."""
    if not amount:
        return "-"
    if amount >= 1_000_000:
        return f"${amount / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    if amount >= 1_000:
        return f"${amount / 1_000:.0f}K"
    return f"${amount}"


def full_money(amount: int | None) -> str:
    return f"${amount:,}" if amount else "-"


@dataclass(frozen=True)
class ContractYear:
    season: str  # "2026-27"
    cap_hit: int | None
    base_salary: int | None
    signing_bonus: int | None
    performance_bonus: int | None
    total_salary: int | None
    clause: str  # "NMC", "NTC", "M-NTC", ""


@dataclass(frozen=True)
class Contract:
    kind: str  # "Standard Contract (Extension)", "Entry-Level Contract", ...
    length: str  # "6 years"
    value: int | None  # total
    cap_percent: str  # "9.63" (of the cap when signed), "" if unknown
    signing_team: str
    signing_date: str  # "Oct. 1, 2021", as CapWages writes it
    expiry_status: str  # "UFA", "RFA", "10.2(c)"
    clause_details: str
    years: tuple[ContractYear, ...]  # oldest first

    @property
    def first_season(self) -> str:
        return self.years[0].season if self.years else ""

    @property
    def last_season(self) -> str:
        return self.years[-1].season if self.years else ""

    def year(self, season: str) -> ContractYear | None:
        return next((y for y in self.years if y.season == season), None)

    def cap_hit(self, season: str | None = None) -> int | None:
        """The cap hit in `season` (else the last year's): it can vary by year."""
        year = (self.year(season) if season else None) or (self.years[-1] if self.years else None)
        return year.cap_hit if year else None

    def clauses(self) -> list[str]:
        return list(dict.fromkeys(y.clause for y in self.years if y.clause))


@dataclass(frozen=True)
class PlayerContracts:
    name: str  # "Quinn Hughes"
    slug: str
    nhl_id: int | None
    team: str  # "MIN"; "" when not on an NHL team
    team_name: str
    position: str
    born: str
    status: str  # "NHL", "AHL", "Inactive", ...
    headshot: str
    contracts: tuple[Contract, ...]  # newest first

    @property
    def url(self) -> str:
        return page_url(self.slug)

    def current(self, season: str) -> Contract | None:
        return next((c for c in self.contracts if c.year(season)), None)

    def upcoming(self, season: str) -> list[Contract]:
        """Signed contracts that start after `season` (extensions), soonest first."""
        later = [c for c in self.contracts if c.first_season > season]
        return sorted(later, key=lambda c: c.first_season)

    def latest(self) -> Contract | None:
        return self.contracts[0] if self.contracts else None


def _text(value: Any) -> str:
    return str(value).strip() if value not in (None, "") else ""


def _display_name(name: str) -> str:
    """'Hughes, Quinn' -> 'Quinn Hughes'."""
    last, sep, first = name.partition(", ")
    return f"{first} {last}" if sep else name


def _year(raw: dict[str, Any]) -> ContractYear:
    return ContractYear(
        season=_text(raw.get("season")),
        cap_hit=money(raw.get("capHit")),
        base_salary=money(raw.get("baseSalary")),
        signing_bonus=money(raw.get("signingBonuses")),
        performance_bonus=money(raw.get("performanceBonuses")),
        total_salary=money(raw.get("totalSalary")),
        clause=_text(raw.get("clause")),
    )


def _contract(raw: dict[str, Any]) -> Contract:
    years = [_year(d) for d in raw.get("details") or () if isinstance(d, dict)]
    return Contract(
        kind=_text(raw.get("type")) or "Contract",
        length=_text(raw.get("length")),
        value=money(raw.get("value")),
        cap_percent=_text(raw.get("capPercent")),
        signing_team=_text(raw.get("signingTeam")),
        signing_date=_text(raw.get("signingDate")),
        expiry_status=_text(raw.get("expiryStatus")),
        clause_details=_text(raw.get("clauseDetails")),
        years=tuple(sorted((y for y in years if y.season), key=lambda y: y.season)),
    )


def parse_player(data: dict[str, Any]) -> PlayerContracts | None:
    """A /api/players/<slug> response; None when it holds no player."""
    body = data.get("data") if isinstance(data, dict) else None
    raw = body.get("player") if isinstance(body, dict) else None
    if not isinstance(raw, dict) or not raw.get("slug"):
        return None
    team = body.get("team") if isinstance(body, dict) else None
    team = team if isinstance(team, dict) else {}
    contracts = [_contract(c) for c in raw.get("contracts") or () if isinstance(c, dict)]
    contracts.sort(key=lambda c: c.last_season, reverse=True)
    try:
        nhl_id = int(raw["nhlId"]) if raw.get("nhlId") else None
    except (TypeError, ValueError):
        nhl_id = None
    return PlayerContracts(
        name=_display_name(_text(raw.get("name"))),
        slug=_text(raw.get("slug")),
        nhl_id=nhl_id,
        team=_text(team.get("tricode")),
        team_name=_text(team.get("label")),
        position=_text(raw.get("pos")),
        born=_text(raw.get("born")),
        status=_text(raw.get("status")),
        headshot=_text(raw.get("headshot")),
        contracts=tuple(contracts),
    )
