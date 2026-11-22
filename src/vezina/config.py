"""Configuration: secrets from the environment, tunables from config.toml.

Every tunable has a default so the bot runs with an empty config file.
Unknown keys are rejected to catch typos early.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

PLACEHOLDER_GIF = (
    "https://external-content.duckduckgo.com/iu/?u=https%3A%2F%2Fmedia.tenor.com"
    "%2FRJbxIevMtuIAAAAC%2Fhockey-hockey-slide.gif"
)


@dataclass(frozen=True)
class BotConfig:
    guild_id: int = 0
    db_path: str = "vezina.sqlite3"
    log_level: str = "INFO"


@dataclass(frozen=True)
class RolesConfig:
    moderator: str = "Moderator"
    unverified: str = "Unverified"
    minor: str = "Junior"  # deliberately innocuous; hidden, not hoisted
    male: str = "Male"
    female: str = "Female"
    unspecified: str = "Unspecified"
    women_in_hockey: str = "Women in Hockey"
    news: str = "News Feed"


@dataclass(frozen=True)
class GamesConfig:
    open_before_minutes: int = 30
    archive_after_minutes: int = 30
    live_poll_seconds: float = 5.0
    schedule_poll_seconds: float = 60.0
    placeholder_gif: str = PLACEHOLDER_GIF


@dataclass(frozen=True)
class StandingsConfig:
    refresh_minutes: int = 10


@dataclass(frozen=True)
class ModerationConfig:
    timeout_minutes: int = 60
    burst_channels: int = 4
    burst_window_seconds: int = 30
    spam_messages: int = 8
    spam_window_seconds: int = 10
    new_account_days: int = 7


@dataclass(frozen=True)
class TeamModsConfig:
    poll_hours: int = 48
    min_turnout: int = 5


@dataclass(frozen=True)
class FeedsConfig:
    poll_minutes: int = 10


@dataclass(frozen=True)
class ArchiveConfig:
    retain_days: int = 14


@dataclass(frozen=True)
class Config:
    token: str = ""
    bot: BotConfig = field(default_factory=BotConfig)
    roles: RolesConfig = field(default_factory=RolesConfig)
    games: GamesConfig = field(default_factory=GamesConfig)
    standings: StandingsConfig = field(default_factory=StandingsConfig)
    moderation: ModerationConfig = field(default_factory=ModerationConfig)
    teammods: TeamModsConfig = field(default_factory=TeamModsConfig)
    feeds: FeedsConfig = field(default_factory=FeedsConfig)
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)


def _build(cls: type, data: dict[str, Any], where: str) -> Any:
    known = {f.name: f for f in fields(cls)}
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f"unknown config keys in [{where}]: {sorted(unknown)}")
    return cls(**data)


def load_config(path: str | Path = "config.toml", env: dict[str, str] | None = None) -> Config:
    """Load config.toml (optional) and DISCORD_TOKEN / VEZINA_GUILD_ID from env."""
    env = os.environ if env is None else env
    path = Path(path)
    raw: dict[str, Any] = tomllib.loads(path.read_text()) if path.exists() else {}

    defaults = Config()
    sections = {
        f.name: type(getattr(defaults, f.name)) for f in fields(Config) if f.name != "token"
    }
    unknown = set(raw) - set(sections)
    if unknown:
        raise ValueError(f"unknown config sections: {sorted(unknown)}")

    built = {name: _build(cls, raw.get(name, {}), name) for name, cls in sections.items()}
    if gid := env.get("VEZINA_GUILD_ID"):
        built["bot"] = BotConfig(**{**built["bot"].__dict__, "guild_id": int(gid)})
    return Config(token=env.get("DISCORD_TOKEN", ""), **built)
