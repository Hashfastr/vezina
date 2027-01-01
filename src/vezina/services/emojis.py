"""Team logo guild emojis: upload missing ones and map emojis <-> teams.

Emoji names come from `Team.emoji_name` (e.g. `nhl_tor`); images are the PNGs
produced by scripts/fetch_logos.py under data/logos/{ABBR}.png (the images use
its larger copies, IMAGE_LOGO_DIR).
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from vezina.nhl.teams import BY_ABBREV, TEAMS, Team

# data/logos at the repository root (scripts/fetch_logos.py), wherever the bot
# is started from
DEFAULT_LOGO_DIR = Path(__file__).resolve().parents[3] / "data" / "logos"
# the same logos at 512 px, for the images the bot draws (pre-game, /score,
# standings, the game cards); DEFAULT_LOGO_DIR's 128 px PNGs are the emojis
IMAGE_LOGO_DIR = DEFAULT_LOGO_DIR / "large"
_BY_EMOJI_NAME: dict[str, Team] = {t.emoji_name: t for t in TEAMS}


class EmojiSlotsError(RuntimeError):
    """The guild has too few free static emoji slots for the team emojis."""


def missing_emojis(existing_names: set[str], teams: Iterable[Team] = TEAMS) -> list[Team]:
    """Teams whose emoji name is not among `existing_names`, in input order."""
    return [t for t in teams if t.emoji_name not in existing_names]


def free_static_slots(guild: Any) -> int:
    static_used = sum(1 for e in guild.emojis if not e.animated)
    return guild.emoji_limit - static_used


async def ensure_team_emojis(guild: Any, logo_dir: Path = DEFAULT_LOGO_DIR) -> int:
    """Upload any missing team emojis to `guild`; return how many were created.

    Raises EmojiSlotsError before uploading anything if they would not all fit.
    """
    todo = missing_emojis({e.name for e in guild.emojis})
    free = free_static_slots(guild)
    if len(todo) > free:
        raise EmojiSlotsError(
            f"need {len(todo)} free static emoji slots for team logos, guild has {free}"
        )
    for team in todo:
        image = (logo_dir / f"{team.abbrev}.png").read_bytes()
        await guild.create_custom_emoji(name=team.emoji_name, image=image, reason="Vezina setup")
    return len(todo)


def team_emoji(guild_or_emojis: Any, abbrev: str) -> str:
    """Inline form of a team's emoji (`<:nhl_tor:123>`), or the abbreviation if absent.

    Accepts a guild (anything with `.emojis`) or an iterable of emojis.
    """
    emojis = getattr(guild_or_emojis, "emojis", guild_or_emojis)
    team = BY_ABBREV.get(abbrev.upper())
    if team is None:
        return abbrev.upper()
    for emoji in emojis:
        if emoji.name == team.emoji_name:
            return str(emoji)
    return team.abbrev


def team_from_emoji(emoji: Any) -> Team | None:
    """Team for a reaction emoji named `nhl_xxx` (Emoji, PartialEmoji or str), else None."""
    name = emoji if isinstance(emoji, str) else getattr(emoji, "name", None)
    return _BY_EMOJI_NAME.get(name) if name else None


# Animated siren around goal / win headlines (bundled from emoji.gg "sirene").
SIREN_NAME = "siren"
SIREN_PATH = Path(__file__).parent.parent / "games" / "data" / "siren.gif"
SIREN_FALLBACK = "🚨"


def siren(guild: Any) -> str:
    """Inline form of the siren emoji (`<a:siren:123>`), or 🚨 if not uploaded."""
    for emoji in getattr(guild, "emojis", ()):
        if emoji.name == SIREN_NAME:
            return str(emoji)
    return SIREN_FALLBACK


async def ensure_siren(guild: Any, path: Path = SIREN_PATH) -> bool:
    """Upload the animated siren emoji if missing; True when it was created.
    Skipped (False) when the guild has no free animated slot."""
    if any(e.name == SIREN_NAME for e in guild.emojis):
        return False
    if sum(1 for e in guild.emojis if e.animated) >= guild.emoji_limit:
        return False
    await guild.create_custom_emoji(name=SIREN_NAME, image=path.read_bytes(), reason="Vezina")
    return True
