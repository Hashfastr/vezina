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

EVENT_CAP = 100  # Discord's limit of scheduled + active events per guild

PLACEHOLDER_GIF = (
    "https://external-content.duckduckgo.com/iu/?u=https%3A%2F%2Fmedia.tenor.com"
    "%2FRJbxIevMtuIAAAAC%2Fhockey-hockey-slide.gif"
)


@dataclass(frozen=True)
class BotConfig:
    guild_id: int = 0
    db_path: str = "vezina.sqlite3"
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        # an unknown name would fail in logging.basicConfig at every start
        levels = logging.getLevelNamesMapping()
        if isinstance(self.log_level, str) and self.log_level.upper() not in levels:
            raise ValueError(f"[bot] log_level: {self.log_level!r} is not one of {sorted(levels)}")


@dataclass(frozen=True)
class RolesConfig:
    admin: str = "Bettmens"  # the server's admin role: /role-order keeps it on top
    # the moderator role's name: matched only while no moderator role ID is set,
    # and the role /setup creates then
    moderator: str = "Moderator"
    moderator_id: int = 0  # the main moderator role by ID (names aren't unique)
    moderator_ids: tuple[int, ...] = ()  # every other moderator role by ID
    unverified: str = "Unverified"
    minor: str = "Junior"  # deliberately innocuous; hidden, not hoisted
    male: str = "Male"
    female: str = "Female"
    unspecified: str = "Unspecified"
    women_in_hockey: str = "Women in Hockey"
    news: str = "News Feed"
    team_moderator: str = "Team Moderator"  # cosmetic, no permissions: team mods hold it
    exiled: str = "Exiled"  # sees only #exile (see cogs.exile)

    def __post_init__(self) -> None:
        ids = tuple(self.moderator_ids)
        for rid in ids:
            if not isinstance(rid, int) or isinstance(rid, bool) or rid <= 0:
                raise ValueError(f"[roles] moderator_ids: expected role IDs (numbers), got {rid!r}")
        object.__setattr__(self, "moderator_ids", ids)

    @property
    def moderator_role_ids(self) -> tuple[int, ...]:
        """Every moderator role's ID: `moderator_id` (the main role) first, then
        `moderator_ids`, without repeats. Empty: the role is matched by name."""
        ids = (self.moderator_id, *self.moderator_ids) if self.moderator_id else self.moderator_ids
        return tuple(dict.fromkeys(ids))


@dataclass(frozen=True)
class GamesConfig:
    open_before_minutes: int = 30
    archive_after_minutes: int = 30
    live_poll_seconds: float = 5.0
    schedule_poll_seconds: float = 60.0
    placeholder_gif: str = PLACEHOLDER_GIF
    # Discord scheduled events for upcoming games (cogs.game_events)
    events_enabled: bool = True
    events_days: int = 14  # games starting within this many days get an event
    events_sync_minutes: float = 15.0
    # of the guild's 100 event slots (EVENT_CAP), keep this many free for the server's own
    events_reserve: int = 10

    def __post_init__(self) -> None:
        if (
            self.events_enabled
            and isinstance(self.events_reserve, int)
            and self.events_reserve >= EVENT_CAP
        ):
            raise ValueError(
                f"[games] events_reserve: must be under {EVENT_CAP} (a server's event slots), "
                f"got {self.events_reserve}; set events_enabled = false to post no game events"
            )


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
    # word lists and domain lists (custom.txt is written here); "" = datasets/ in the checkout
    datasets_dir: str = ""
    # security: this many messages in this many different channels within the
    # window quarantines the member (hacked-account behaviour)
    hop_messages: int = 3
    hop_channels: int = 3
    hop_window_seconds: int = 10
    # messages in game channels (the Games category, their threads too) don't
    # count toward a hop: fans post GOAL there and in #hockey-general at the same moment
    hop_ignore_game_channels: bool = True
    excess_cussing: int = 4  # this many mild swears in one message is removed
    vertical_blank_lines: int = 5  # removed: this many extra empty lines (moderation.vertical) ...
    vertical_short_lines: int = 8  # ... or this many lines of at most 5 words
    # sites with Discord-like names that aren't fakes (subdomains too), besides
    # the built-in list (vezina.moderation.impersonation.ALLOWED_THIRD_PARTY)
    discord_lookalike_allow: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        domains = tuple(self.discord_lookalike_allow)
        for domain in domains:
            if not isinstance(domain, str) or "." not in domain or len(domain.split()) != 1:
                raise ValueError(
                    f"[moderation] discord_lookalike_allow: expected domains, got {domain!r}"
                )
        normalised = tuple(d.strip().strip(".").lower() for d in domains)
        object.__setattr__(self, "discord_lookalike_allow", normalised)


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
class ModLogConfig:
    # JSON Lines file of every logged event; "" = modlog.jsonl next to the database
    path: str = ""


@dataclass(frozen=True)
class PostsConfig:
    # where /post reads announcement.md and rules.md (relative to the working directory)
    dir: str = "content"


@dataclass(frozen=True)
class ExileConfig:
    # user IDs kept in #exile (see cogs.exile); taking an ID out lets them back in.
    # /exile add/remove manage the list too, for users not listed here.
    user_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        ids = tuple(self.user_ids)
        for uid in ids:
            if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
                raise ValueError(f"[exile] user_ids: expected user IDs (numbers), got {uid!r}")
        object.__setattr__(self, "user_ids", ids)


@dataclass(frozen=True)
class BoardingConfig:
    # #boarding: posts whose unique reactors beat the server average by over one
    # standard deviation are reposted there (see vezina.boarding.rules)
    enabled: bool = True
    min_reactors: int = 3  # never board a post with fewer unique reactors
    min_history: int = 20  # reacted posts needed before the average means anything
    max_age_days: int = 7  # older posts aren't boarded; who reacted is then forgotten
    # alt-account guards: newer reactors don't count toward a post's score
    min_account_days: int = 7  # Discord account age
    min_member_days: int = 3  # time in this server


@dataclass(frozen=True)
class VirusTotalConfig:
    # links members post are looked up on VirusTotal (vezina.moderation.virustotal);
    # "" = off. Env VIRUSTOTAL_API_KEY, when set, wins over this. Kept out of repr().
    api_key: str = field(default="", repr=False)
    # engines flagging a link (malicious + suspicious; the "10" of VirusTotal's
    # "10/94") at or above this quarantines the poster
    threshold: int = 10
    # and at least this many engines say "malicious" (0 = off): tightens `threshold`
    min_malicious: int = 0
    # the free public API's limits (non-commercial use only); per UTC day/month
    requests_per_minute: int = 4
    requests_per_day: int = 500
    requests_per_month: int = 15_500
    member_lookups_per_hour: int = 10  # VirusTotal requests one member's links may cost an hour
    member_requests_per_day: int = 50  # ... and in a day (a tenth of the free daily quota)
    clean_cache_days: int = 1  # a clean result is trusted this long; a malicious one forever
    # VirusTotal's own result older than this is submitted for a new analysis:
    # a clean one (a site can turn malicious after its first scan)...
    rescan_clean_after_hours: int = 24
    # ... and a flagging one (0 = never: acted on however old)
    rescan_flagged_after_days: int = 0
    skip_domains: tuple[
        str, ...
    ] = ()  # never looked up (subdomains too), besides the built-in list

    def __post_init__(self) -> None:
        if isinstance(self.threshold, bool) or not isinstance(self.threshold, int):
            raise ValueError(
                f"[virustotal] threshold: a whole number of engines, got {self.threshold!r}"
            )
        if self.threshold < 1:
            raise ValueError(f"[virustotal] threshold: must be at least 1, got {self.threshold}")
        for key, least in ("rescan_clean_after_hours", 1), ("rescan_flagged_after_days", 0):
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, int) or value < least:
                wanted = "greater than 0" if least else "0 (never) or more"
                raise ValueError(f"[virustotal] {key}: a whole number {wanted}, got {value!r}")
        domains = tuple(self.skip_domains)
        for domain in domains:
            if not isinstance(domain, str) or not domain.strip():
                raise ValueError(f"[virustotal] skip_domains: expected domains, got {domain!r}")
        object.__setattr__(self, "skip_domains", tuple(d.strip().lower() for d in domains))


@dataclass(frozen=True)
class Config:
    token: str = field(default="", repr=False)  # secret: kept out of repr()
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
    modlog: ModLogConfig = field(default_factory=ModLogConfig)
    posts: PostsConfig = field(default_factory=PostsConfig)
    boarding: BoardingConfig = field(default_factory=BoardingConfig)
    exile: ExileConfig = field(default_factory=ExileConfig)
    virustotal: VirusTotalConfig = field(default_factory=VirusTotalConfig)


# intervals a loop sleeps between runs: 0 would poll Discord/the NHL non-stop
POSITIVE = frozenset(
    {
        "games.live_poll_seconds",
        "games.schedule_poll_seconds",
        "games.events_sync_minutes",
        "standings.refresh_minutes",
        "feeds.poll_minutes",
        "boarding.min_reactors",
        "moderation.hop_messages",
        "moderation.hop_channels",
        "moderation.hop_window_seconds",
        "moderation.spam_window_seconds",
        "moderation.burst_window_seconds",
        "moderation.excess_cussing",
        "moderation.vertical_blank_lines",
        "moderation.vertical_short_lines",
        "boarding.max_age_days",
        "virustotal.requests_per_minute",
        "virustotal.requests_per_day",
        "virustotal.requests_per_month",
        "virustotal.member_lookups_per_hour",
        "virustotal.member_requests_per_day",
    }
)

# (least, most) for settings a small or large value breaks; None = no upper bound
BOUNDS: dict[str, tuple[int, int | None]] = {
    # 1 would make every message spam, every message a cross-channel burst
    "moderation.spam_messages": (2, None),
    "moderation.burst_channels": (2, None),
    # Discord's timeouts: 0 mutes no one, over 28 days is refused
    "moderation.timeout_minutes": (1, 40_320),
    "moderation.keep_muted_hours": (1, 672),
    # 0 would delete a departed member's data (and archived channels) at once
    "privacy.retain_departed_days": (1, None),
    "archive.retain_days": (1, None),
    # 0 looks every clean link up again (the quota); over a month trusts a site
    # that turned malicious since
    "virustotal.clean_cache_days": (1, 30),
}


def _check_value(where: str, key: str, value: Any, default: Any) -> None:
    """Reject a value of the wrong TOML type (e.g. a quoted guild_id, which would
    match no guild and silently drop every event), negative numbers, and numbers
    outside their BOUNDS."""
    expected = type(default)
    if expected is tuple:  # TOML arrays; element checks are the section's own
        ok = isinstance(value, list | tuple)
    elif expected is float:
        ok = isinstance(value, int | float) and not isinstance(value, bool)
    elif expected is int:
        ok = isinstance(value, int) and not isinstance(value, bool)
    else:
        ok = isinstance(value, expected)
    if not ok:
        wanted = "array" if expected is tuple else expected.__name__
        raise ValueError(
            f"[{where}] {key}: expected {wanted}, got {type(value).__name__} {value!r}"
        )
    if expected in (int, float):
        _check_range(where, key, value)


def _check_range(where: str, key: str, value: float) -> None:
    """A number's BOUNDS; else greater than 0 for POSITIVE keys, 0 or more for the rest."""
    if f"{where}.{key}" in BOUNDS:
        least, most = BOUNDS[f"{where}.{key}"]
        if value < least or (most is not None and value > most):
            span = f"at least {least}" if most is None else f"from {least} to {most}"
            raise ValueError(f"[{where}] {key}: must be {span}, got {value!r}")
        return
    positive = f"{where}.{key}" in POSITIVE
    if value < 0 or (positive and value == 0):
        least = "greater than 0" if positive else "0 or more"
        raise ValueError(f"[{where}] {key}: must be {least}, got {value!r}")


def _build(cls: type, data: Any, where: str) -> Any:
    if not isinstance(data, dict):
        raise ValueError(f"[{where}] must be a table, got {type(data).__name__}")
    known = {f.name: f for f in fields(cls)}
    old = set(data) & (DEPRECATED.get(where, frozenset()) - set(known))
    if old:
        log.warning("ignoring removed config keys in [%s]: %s", where, sorted(old))
        data = {k: v for k, v in data.items() if k not in old}
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f"unknown config keys in [{where}]: {sorted(unknown)}")
    for key, value in data.items():
        _check_value(where, key, value, known[key].default)
    return cls(**data)


def read_env_file(path: str | Path) -> dict[str, str]:
    """Parse a .env file: KEY=VALUE lines, `#` comments, optional `export ` and quotes.
    A missing or unreadable file gives nothing: under systemd the file is
    root-only and the unit's EnvironmentFile already put it in the environment."""
    try:
        text = Path(path).read_text()
    except (FileNotFoundError, PermissionError):
        return {}
    values = {}
    for line in text.splitlines():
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
    """Load config.toml (optional, but not a directory) and DISCORD_TOKEN /
    VEZINA_GUILD_ID / VEZINA_DB_PATH (the last two override [bot] guild_id / db_path; the
    container sets VEZINA_DB_PATH so the database lands on its volume whatever
    config.toml says) / VIRUSTOTAL_API_KEY (overrides [virustotal] api_key).

    Secrets come from the process environment, falling back to `env_file`
    (real environment variables win). Passing `env` skips both, for tests.
    """
    if env is None:
        env = {**read_env_file(env_file), **os.environ}
    path = Path(path)
    if path.is_dir():
        # podman compose creates a directory for a missing bind-mounted file
        raise ValueError(
            f"{path} is a directory, not a config file: remove it and create the file "
            "(cp config.example.toml config.toml; an empty file is fine)"
        )
    raw: dict[str, Any] = tomllib.loads(path.read_text()) if path.is_file() else {}

    defaults = Config()
    sections = {
        f.name: type(getattr(defaults, f.name)) for f in fields(Config) if f.name != "token"
    }
    unknown = set(raw) - set(sections)
    if unknown:
        raise ValueError(f"unknown config sections: {sorted(unknown)}")

    built = {name: _build(cls, raw.get(name, {}), name) for name, cls in sections.items()}
    if gid := env.get("VEZINA_GUILD_ID", "").strip():
        if not gid.isdigit():
            raise ValueError(f"VEZINA_GUILD_ID: expected a server ID (digits), got {gid!r}")
        built["bot"] = BotConfig(**{**built["bot"].__dict__, "guild_id": int(gid)})
    if db_path := env.get("VEZINA_DB_PATH", "").strip():
        built["bot"] = BotConfig(**{**built["bot"].__dict__, "db_path": db_path})
    if vt_key := env.get("VIRUSTOTAL_API_KEY", "").strip():
        built["virustotal"] = VirusTotalConfig(
            **{**built["virustotal"].__dict__, "api_key": vt_key}
        )
    return Config(token=env.get("DISCORD_TOKEN", ""), **built)
