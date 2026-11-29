"""Configuration: secrets from the environment, tunables from config.toml.

Every tunable has a default so the bot runs with an empty config file.
Unknown keys are rejected to catch typos early, except settings that were
removed (DEPRECATED): those are dropped with a warning, so an old config.toml
still boots.
"""

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger(__name__)

# {section: {removed key}}: ignored (with a warning) instead of rejected
DEPRECATED: dict[str, frozenset[str]] = {
    "teammods": frozenset({"poll_hours"}),  # polls now close at midnight (poll_timezone)
}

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
    moderator_id: int = 0  # match the moderator role by ID (names aren't unique)
    unverified: str = "Unverified"
    minor: str = "Junior"  # deliberately innocuous; hidden, not hoisted
    male: str = "Male"
    female: str = "Female"
    unspecified: str = "Unspecified"
    women_in_hockey: str = "Women in Hockey"
    news: str = "News Feed"
    team_moderator: str = "Team Moderator"  # cosmetic, no permissions: team mods hold it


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
    keep_muted_hours: int = 24  # "Keep muted" on a report: Discord allows up to 28 days
    burst_channels: int = 4
    burst_window_seconds: int = 30
    spam_messages: int = 8
    spam_window_seconds: int = 10
    new_account_days: int = 7


@dataclass(frozen=True)
class TeamModsConfig:
    # Polls close at midnight ending the day after they open, in this timezone.
    poll_timezone: str = "America/New_York"
    min_turnout: int = 5
    # Alt-account and team-hopping guards for nominators, nominees and voters.
    min_account_days: int = 7  # Discord account age
    min_member_days: int = 3  # time in this server
    minors_can_moderate: bool = False
    max_open_per_nominator: int = 1

    def __post_init__(self) -> None:
        try:
            ZoneInfo(self.poll_timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"[teammods] poll_timezone: unknown timezone {self.poll_timezone!r}"
            ) from exc


@dataclass(frozen=True)
class FeedsConfig:
    poll_minutes: int = 10


LINK_MODES = ("repost", "reply")
TWITTER_PROXIES = ("fxtwitter.com", "fixupx.com", "vxtwitter.com")


@dataclass(frozen=True)
class LinksConfig:
    # Fix links members post: embed proxies (x.com -> fxtwitter.com, instagram.com
    # -> kkinstagram.com, ...) and tracking parameters removed (utm_*, si, fbclid).
    enabled: bool = False
    # repost: delete the message and re-send it fixed through a webhook as the
    # member (falls back to reply when it can't); reply: answer with the fixed links
    mode: str = "repost"
    twitter_proxy: str = "fxtwitter.com"

    def __post_init__(self) -> None:
        if self.mode not in LINK_MODES:
            raise ValueError(f"[links] mode: {self.mode!r} is not one of {LINK_MODES}")
        if self.twitter_proxy not in TWITTER_PROXIES:
            raise ValueError(
                f"[links] twitter_proxy: {self.twitter_proxy!r} is not one of {TWITTER_PROXIES}"
            )


@dataclass(frozen=True)
class ArchiveConfig:
    retain_days: int = 14


@dataclass(frozen=True)
class PrivacyConfig:
    retain_departed_days: int = 90  # then a departed member's profile and reports go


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
    links: LinksConfig = field(default_factory=LinksConfig)
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)
    privacy: PrivacyConfig = field(default_factory=PrivacyConfig)


def _build(cls: type, data: dict[str, Any], where: str) -> Any:
    known = {f.name: f for f in fields(cls)}
    old = set(data) & (DEPRECATED.get(where, frozenset()) - set(known))
    if old:
        log.warning("ignoring removed config keys in [%s]: %s", where, sorted(old))
        data = {k: v for k, v in data.items() if k not in old}
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f"unknown config keys in [{where}]: {sorted(unknown)}")
    return cls(**data)


def read_env_file(path: str | Path) -> dict[str, str]:
    """Parse a .env file: KEY=VALUE lines, `#` comments, optional `export ` and quotes."""
    path = Path(path)
    if not path.exists():
        return {}
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip().removeprefix("export ").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def load_config(
    path: str | Path = "config.toml",
    env: dict[str, str] | None = None,
    env_file: str | Path = ".env",
) -> Config:
    """Load config.toml (optional) and DISCORD_TOKEN / VEZINA_GUILD_ID.

    Secrets come from the process environment, falling back to `env_file`
    (real environment variables win). Passing `env` skips both, for tests.
    """
    if env is None:
        env = {**read_env_file(env_file), **os.environ}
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
