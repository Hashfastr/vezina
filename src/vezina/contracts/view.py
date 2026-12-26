"""The /contract embed. Pure.

The contract in force this league year (cap hit, term, total, how it ends,
clauses) with a year-by-year table, then any signed extension. A player with
no deal this season shows their extension, else how their last deal ended.
"""

from __future__ import annotations

import discord

from vezina.contracts.capwages import (
    Contract,
    PlayerContracts,
    full_money,
    short_money,
)
from vezina.contracts.players import Player
from vezina.nhl.teams import BY_ABBREV
from vezina.services.text import EMBED_FIELD_MAX

COLOUR = 0x4B5260
FOOTER = "Source: CapWages · amounts in USD"
CURRENT = "▸"
MAX_CANDIDATES = 10


def _season_count(contract: Contract, season: str) -> int:
    return sum(1 for y in contract.years if y.season >= season)


def summary(contract: Contract, season: str) -> list[str]:
    """A few lines on one contract: cap hit, term and total, how it ends, clauses."""
    cap = contract.cap_hit(season)
    percent = f" ({contract.cap_percent}% of the cap)" if contract.cap_percent else ""
    term = ", ".join(x for x in (contract.length, f"{full_money(contract.value)} total") if x)
    lines = [f"**Cap hit {full_money(cap)}**{percent} · {term}"]
    signed = " ".join(
        x
        for x in (
            contract.kind,
            f"signed {contract.signing_date}" if contract.signing_date else "",
            f"with {contract.signing_team}" if contract.signing_team else "",
        )
        if x
    )
    lines.append(signed)
    if contract.last_season:
        ends = f"Runs {contract.first_season} to {contract.last_season}"
        left = _season_count(contract, season)
        if contract.first_season <= season <= contract.last_season:
            ends += f" ({left} season{'s' if left != 1 else ''} left, this one included)"
        if contract.expiry_status:
            ends += f", then **{contract.expiry_status}**"
        lines.append(ends)
    if clauses := contract.clauses():
        details = contract.clause_details.rstrip(".")
        detail = f" ({contract.clause_details})" if details and details not in clauses else ""
        lines.append(f"Clauses: {', '.join(clauses)}{detail}")
    return lines


def year_table(contract: Contract, season: str) -> str:
    """A code block, one row per season; this season marked."""
    rows = [f"  {'Season':<8}{'Cap hit':>8} {'Salary':>8} {'Bonus':>8} {'Clause'}"]
    for y in contract.years:
        mark = CURRENT if y.season == season else " "
        rows.append(
            f"{mark} {y.season:<8}{short_money(y.cap_hit):>8} {short_money(y.base_salary):>8} "
            f"{short_money(y.signing_bonus):>8} {y.clause}".rstrip()
        )
    table = "```\n" + "\n".join(rows) + "\n```"
    if len(table) > EMBED_FIELD_MAX:  # never with real contracts (8 years at most)
        table = "```\n" + "\n".join(rows[: (EMBED_FIELD_MAX // 50)]) + "\n```"
    return table


def contract_embed(found: PlayerContracts, season: str) -> discord.Embed:
    team = BY_ABBREV.get(found.team)
    who = " · ".join(x for x in (found.team_name or found.status, found.position) if x)
    embed = discord.Embed(
        title=found.name,
        url=found.url,
        colour=team.color if team else COLOUR,
    )
    if found.headshot.startswith("https://"):
        embed.set_thumbnail(url=found.headshot)
    current = found.current(season)
    upcoming = found.upcoming(season)
    lines = [who] if who else []
    if current is not None:
        lines += summary(current, season)
        embed.add_field(name=f"Contract ({season} marked)", value=year_table(current, season))
    elif not upcoming:
        latest = found.latest()
        if latest is None:
            lines.append(f"CapWages lists no contract for {found.name}.")
        else:
            status = f" (**{latest.expiry_status}**)" if latest.expiry_status else ""
            lines.append(
                f"No contract for {season}. Last deal ended in {latest.last_season}{status}:"
            )
            lines += summary(latest, season)
    for extension in upcoming:
        embed.add_field(
            name=f"Signed: {extension.kind}, from {extension.first_season}",
            value="\n".join(summary(extension, season)) + "\n" + year_table(extension, season),
            inline=False,
        )
    embed.description = "\n".join(lines)
    embed.set_footer(text=FOOTER)
    return embed


def did_you_mean(text: str, candidates: tuple[Player, ...] | list[Player]) -> str:
    shown = list(candidates)[:MAX_CANDIDATES]
    listed = "\n".join(f"• {p.label}" for p in shown)
    return (
        f"More than one player matches **{discord.utils.escape_markdown(text)}**:\n{listed}\n"
        "Run `/contract` again with the full name, or pick one from the suggestions."
    )


def not_found(text: str) -> str:
    return (
        f"No NHL player matches **{discord.utils.escape_markdown(text)}**. "
        "Check the spelling, or pick from the suggestions as you type."
    )
