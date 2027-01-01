"""Configuration: secrets from the environment, tunables from config.toml.

Every tunable has a default so the bot runs with an empty config file.
Unknown keys are rejected to catch typos early, except settings that were
removed (DEPRECATED): those are dropped with a warning, so an old config.toml
still boots.
"""

from __future__ import annotations

import logging
import os
import re
import tomllib
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from vezina.moderation.wordlists import normalize
from vezina.odds.cache import cache_path as odds_cache_path

log = logging.getLogger(__name__)

# {section: {removed key}}: ignored (with a warning) instead of rejected
DEPRECATED: dict[str, frozenset[str]] = {
    "games": frozenset({"placeholder_gif"}),  # every GIF event has a built-in default
    "roles": frozenset({"women_in_hockey"}),  # its channel left the layout in 1.2
}

# {section: {key: environment variable}}: secrets that only come from the
# environment (.env); a config.toml that sets one is rejected, naming the variable
ENV_ONLY: dict[str, dict[str, str]] = {
    "odds": {"api_key": "ODDS_API_KEY"},
}

EVENT_CAP = 100  # Discord's limit of scheduled + active events per guild


def _discord_ids(values: Iterable[Any], where: str, what: str) -> tuple[int, ...]:
    """`values` as a tuple of Discord IDs (positive ints); else ValueError naming
    the setting (`where`) and the kind of ID (`what`)."""
    ids = tuple(values)
    for value in ids:
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"{where}: expected {what} IDs (numbers), got {value!r}")
    return ids


SERVER_NAME_MAX = 100  # [bot] server_name / invite_link: drawn on one line each
INVITE_LINK_MAX = 200


@dataclass(frozen=True)
class BotConfig:
    guild_id: int = 0
    db_path: str = "vezina.sqlite3"
    log_level: str = "INFO"
    # registers /debug and /gamesim (cogs.debug, cogs.game_sim) and, with betting
    # on, the example games (vezina.parlays.example); off in production
    debug: bool = False
    setup: bool = False  # registers /cutover (cogs.cutover): on for a server migration only
    # shown large under the end-of-game card's boxscore ("" = left out); env
    # SERVER_NAME / INVITE_LINK win
    server_name: str = ""
    invite_link: str = ""

    def __post_init__(self) -> None:
        for key, most in (("server_name", SERVER_NAME_MAX), ("invite_link", INVITE_LINK_MAX)):
            value = getattr(self, key)
            if isinstance(value, str) and len(value) > most:
                raise ValueError(
                    f"[bot] {key} / {key.upper()}: at most {most} characters, got {len(value)}"
                )
        # an unknown name would fail in logging.basicConfig at every start
        levels = logging.getLevelNamesMapping()
        if isinstance(self.log_level, str) and self.log_level.upper() not in levels:
            raise ValueError(f"[bot] log_level: {self.log_level!r} is not one of {sorted(levels)}")


@dataclass(frozen=True)
class RolesConfig:
    admin: str = "Bettmens"  # the server's admin role: /setup's role order keeps it on top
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
    news: str = "News Feed"
    swear_jar: str = "Swear Jar"  # self-service: sees #swear-jar (🤬 in #role-select)
    gambling: str = "Gambling"  # self-service: sees the stocks category (💰 in #role-select)
    team_moderator: str = "Team Moderator"  # cosmetic, no permissions: team mods hold it
    exiled: str = "Exiled"  # sees only #exile (see cogs.exile)

    def __post_init__(self) -> None:
        ids = _discord_ids(self.moderator_ids, "[roles] moderator_ids", "role")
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
    # Discord scheduled events for upcoming games (cogs.game_events)
    events_enabled: bool = True
    events_days: int = 14  # games starting within this many days get an event
    events_sync_minutes: float = 15.0
    # of the guild's 100 event slots (EVENT_CAP), keep this many free for the server's own
    events_reserve: int = 10
    # the end-of-game card calls a win an upset when the winner's closing
    # moneyline chance (margin removed) was at most this; needs [parlays] odds
    underdog_max_chance: float = 0.40
    # the game summary (end-of-game card) waits for the NHL's data this long
    # after the final, holding the channel's archive meanwhile; past it, nothing
    # is posted (never an incomplete card)
    summary_max_wait_minutes: int = 180

    def __post_init__(self) -> None:
        wait = self.summary_max_wait_minutes
        if isinstance(wait, int) and not isinstance(wait, bool) and wait <= 0:
            raise ValueError(f"[games] summary_max_wait_minutes: more than 0, got {wait}")
        chance = self.underdog_max_chance
        if isinstance(chance, bool) or not isinstance(chance, int | float) or not 0 < chance < 0.5:
            raise ValueError(f"[games] underdog_max_chance: above 0 and under 0.5, got {chance!r}")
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
    # where /post reads announcement.md, rules.md and exile.md (/setup posts exile.md
    # itself); relative to the working directory
    dir: str = "content"


@dataclass(frozen=True)
class ExileConfig:
    # user IDs kept in #exile (see cogs.exile); taking an ID out lets them back in.
    # /exile add (and taking the Exiled role off by hand) manage the list too, for
    # users not listed here.
    user_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "user_ids", _discord_ids(self.user_ids, "[exile] user_ids", "user")
        )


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


ODDS_PROVIDERS = ("nhl", "the-odds-api")  # vezina.odds.providers NHL_FEED, THE_ODDS_API
MAX_ODDS_BOOKMAKERS = 10  # The Odds API bills up to 10 bookmakers as one region
# The Odds API's NHL player prop markets [odds] prop_markets may name
# (vezina.odds.the_odds_api PROP_API_MARKETS maps them to bets)
PROP_MARKET_KEYS = (
    "player_goal_scorer_anytime",
    "player_goal_scorer_first",
    "player_goal_scorer_last",
    "player_goals",
    "player_assists",
    "player_points",
    "player_shots_on_goal",
    "player_blocked_shots",
    "player_power_play_points",
    "player_total_saves",
    "player_goals_alternate",
    "player_assists_alternate",
    "player_points_alternate",
    "player_shots_on_goal_alternate",
    "player_blocked_shots_alternate",
    "player_power_play_points_alternate",
    "player_total_saves_alternate",
)


@dataclass(frozen=True)
class OddsConfig:
    # the odds cache's SQLite file (vezina.odds); "" = odds.sqlite3 next to the database
    cache_path: str = ""
    # where odds come from: "nhl" (the NHL's own partner feed, free, no key) or
    # "the-odds-api" (metered, needs ODDS_API_KEY)
    provider: str = "nhl"
    # "the-odds-api" = asked when the provider fails or has no prices for the
    # upcoming games (only with ODDS_API_KEY); "" = none
    fallback: str = ""
    nhl_country: str = "US"  # the NHL feed's partner: US = DraftKings, CA = FanDuel
    # The Odds API's key: only from env ODDS_API_KEY (.env; ENV_ONLY). Kept out of repr().
    api_key: str = field(default="", repr=False)
    # The Odds API bookmakers, by priority: a market's prices come from the first
    # that has it; () = every US bookmaker, the first listed with the market
    bookmakers: tuple[str, ...] = ("draftkings", "fanduel")
    requests_per_month: int = 500  # The Odds API credits a month (500 = the free plan)
    reserve: int = 100  # credits scheduled refreshes leave for on-demand ones
    # scheduled refreshes on game days, in minutes before the day's first puck
    # drop and before each later wave of puck drops
    refresh_minutes_before_first: tuple[int, ...] = (600, 120, 30)
    refresh_minutes_before_wave: tuple[int, ...] = (30,)
    # the least time between two calls to a source; the free NHL feed is
    # refreshed this often on game days (until the last puck drop)
    min_refresh_minutes: int = 15
    # player props (vezina-bra): The Odds API markets (PROP_MARKET_KEYS) fetched
    # one game at a time, only when a member asks (/props, or a prop bet
    # on stale odds); a call costs up to one credit per market. () = no props
    prop_markets: tuple[str, ...] = (
        "player_goal_scorer_anytime",
        "player_points",
        "player_assists",
        "player_shots_on_goal",
        "player_total_saves",
    )
    props_hours_before: int = 8  # a game's props are fetched only this close to puck drop
    # props spend at most this many credits in 24 hours, and never more than the
    # month's credits left (less the reserve) shared evenly over its days left
    props_credits_per_day: int = 100
    # game markets refreshed on a member's request (/odds, /bet, the bet page,
    # placing) from a metered source spend at most this many credits in 24
    # hours (The Odds API: 3 a call, so 6 = two calls); 0 = never on request,
    # only on schedule
    on_demand_credits_per_day: int = 6

    def __post_init__(self) -> None:
        if self.provider not in ODDS_PROVIDERS:
            raise ValueError(
                f"[odds] provider: one of {', '.join(ODDS_PROVIDERS)}, got {self.provider!r}"
            )
        if self.fallback not in ("", "the-odds-api") or self.fallback == self.provider:
            raise ValueError(
                f'[odds] fallback: "" or "the-odds-api" (not the provider itself), '
                f"got {self.fallback!r}"
            )
        country = self.nhl_country
        if not (isinstance(country, str) and len(country) == 2 and country.isalpha()):
            raise ValueError(f'[odds] nhl_country: a country code like "US", got {country!r}')
        object.__setattr__(self, "nhl_country", country.upper())
        books = tuple(self.bookmakers)
        if len(books) > MAX_ODDS_BOOKMAKERS or not all(
            isinstance(b, str) and b.strip() for b in books
        ):
            raise ValueError(
                f"[odds] bookmakers: up to {MAX_ODDS_BOOKMAKERS} bookmaker keys "
                f'(e.g. "draftkings"), got {self.bookmakers!r}'
            )
        object.__setattr__(self, "bookmakers", tuple(b.strip().lower() for b in books))
        if self.reserve >= self.requests_per_month:
            raise ValueError(
                f"[odds] reserve: must be less than requests_per_month "
                f"({self.requests_per_month}), got {self.reserve}"
            )
        for key in "refresh_minutes_before_first", "refresh_minutes_before_wave":
            object.__setattr__(self, key, _refresh_minutes(key, getattr(self, key)))
        markets = tuple(self.prop_markets)
        if len(set(markets)) != len(markets) or not set(markets) <= set(PROP_MARKET_KEYS):
            raise ValueError(
                f"[odds] prop_markets: distinct keys among {', '.join(PROP_MARKET_KEYS)}, "
                f"got {self.prop_markets!r}"
            )
        object.__setattr__(self, "prop_markets", markets)
        if self.props_credits_per_day < len(markets):  # a call's worst cost never fits
            raise ValueError(
                f"[odds] props_credits_per_day: at least one per prop market "
                f"({len(markets)}), got {self.props_credits_per_day}"
            )


def _refresh_minutes(key: str, value: Any) -> tuple[int, ...]:
    """An [odds] refresh_minutes_* list, checked: whole minutes within a day,
    largest first, without duplicates."""
    minutes = tuple(value)
    for m in minutes:
        if isinstance(m, bool) or not isinstance(m, int) or not 0 < m <= 24 * 60:
            raise ValueError(f"[odds] {key}: whole minutes from 1 to 1440, got {value!r}")
    return tuple(sorted(set(minutes), reverse=True))


# the most legs a slip can have: [parlays] max_legs can't exceed it, and
# /bet-void's `leg` option goes up to it
MAX_LEGS = 10


@dataclass(frozen=True)
class ParlaysConfig:
    # betting (cogs.parlays): off = no betting commands (/bet ...) or /balance, no odds calls,
    # no odds cache file, no settlement; open bets wait, untouched, until it is on
    enabled: bool = False
    max_legs: int = MAX_LEGS  # legs per slip (1 is a game or player bet)
    max_open: int = 10  # open bets per member
    max_stake: int = 0  # points per bet; 0 = no limit but the member's cash
    max_payout: int = 0  # a win pays at most this (never less than the stake); 0 = no cap
    bet_max_age_minutes: int = 60  # older odds are refreshed first, else the leg is refused
    void_after_hours: int = 48  # a game not final this long after its start is voided
    dm_results: bool = True  # DM the owner of a private bet when it settles
    # a same game parlay's odds (vezina-nna): its legs' odds multiplied, times this
    # for each leg after the first, since a game's bets move together and no odds
    # source prices them together; above 0, at most 1, in thousandths (0.85)
    same_game_factor: float = 0.85

    def __post_init__(self) -> None:
        factor = self.same_game_factor
        if (
            isinstance(factor, bool)
            or not isinstance(factor, int | float)
            or not 0 < factor <= 1
            or (Decimal(str(factor)) * 1000) % 1 != 0
        ):
            raise ValueError(
                "[parlays] same_game_factor: above 0 and at most 1, in thousandths "
                f"(like 0.85), got {factor!r}"
            )


def _public_url(url: str) -> None:
    """[web] public_url: an http(s) base URL the bet links start with, like
    "https://bets.example.com": no path (the page loads /static/... from the
    host's root), trailing slash, query or fragment."""
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.path
        or parts.query
        or parts.fragment
        or url.endswith("/")
        or len(url.split()) != 1
    ):
        raise ValueError(
            "[web] public_url: an http(s) URL of a whole host, without a path or "
            f'trailing slash, like "https://bets.example.com", got {url!r}'
        )


@dataclass(frozen=True)
class WebConfig:
    # the bet slip web page (vezina.web, cogs.web; epic vezina-ojs): off = no
    # listener and no links. Needs [parlays] enabled (checked by Config)
    enabled: bool = False
    # the address the page listens on: keep it local and put a reverse proxy
    # (TLS) in front; env VEZINA_WEB_HOST wins (compose.yaml sets 0.0.0.0, the
    # container's own interface, published to the host's 127.0.0.1 only)
    host: str = "127.0.0.1"
    port: int = 8080
    # where members reach the page, e.g. "https://bets.example.com" (the reverse
    # proxy in front of host:port; a whole host, no path): bet links start with
    # it. Required when enabled
    public_url: str = ""
    link_hours: int = 24  # a link to a slip not yet placed works this long

    def __post_init__(self) -> None:
        if not self.host.strip() or len(self.host.split()) != 1:
            raise ValueError(f'[web] host: an address like "127.0.0.1", got {self.host!r}')
        if self.public_url:
            _public_url(self.public_url)
        elif self.enabled:
            raise ValueError(
                '[web] public_url: required with enabled = true (like "https://bets.example.com")'
            )


MAX_PRAISE_CONTEXT = 10  # earlier messages one #mod-log praise entry can quote
# letters or digits a name of the bot needs, read like the word lists (`normalize`: Latin
# letters and digits only): "ty" would be thanks
PRAISE_NAME_LEAST = 3
# a server emoji as Discord writes it
_SERVER_EMOJI = re.compile(r"<a?:\w{2,32}:\d{15,21}>")
_KEYCAP = re.compile("[0-9#*]\ufe0f?\u20e3")  # 1️⃣, #️⃣


def _unicode_emoji(value: str) -> bool:
    """Whether `value` can be a Unicode emoji to Discord: a few symbols (❤️,
    🇨🇦, 👍🏽), a character asked to show as one (‼️: U+FE0F) or a keycap
    (1️⃣); no letters, digits or spaces (":heart:", "123" and the arrow "\u2192"
    are no emoji)."""
    if _KEYCAP.fullmatch(value):
        return True
    return (
        0 < len(value) <= 16
        and (any(unicodedata.category(c) == "So" for c in value) or "\ufe0f" in value[1:])
        and not any(c.isspace() or (c.isascii() and c.isalnum()) for c in value)
    )


def _reaction(key: str, value: str) -> None:
    """A [praise] emoji: a Unicode emoji (`_unicode_emoji`) or a server emoji
    as "<:name:id>"."""
    if not (_unicode_emoji(value) or _SERVER_EMOJI.fullmatch(value)):
        raise ValueError(
            f'[praise] {key}: an emoji like "❤️" or a server emoji like '
            f'"<:name:123456789012345678>", got {value!r}'
        )


@dataclass(frozen=True)
class PraiseConfig:
    # Vezina reacts to thanks and insults aimed at it (datasets/praise.txt and
    # insults.txt, see cogs.praise) and logs the messages before them to #mod-log
    enabled: bool = True
    # what else members call it; "Vezina" and its server nickname always count
    aliases: tuple[str, ...] = ()
    praise_emoji: str = "❤️"
    insult_emoji: str = "😢"
    log_cooldown_minutes: int = 10  # one #mod-log entry per member this often; 0 = every time
    context_messages: int = 5  # earlier messages the entry quotes (0 to MAX_PRAISE_CONTEXT)

    def __post_init__(self) -> None:
        aliases = tuple(self.aliases)
        for alias in aliases:
            if (
                not isinstance(alias, str)
                or len("".join(normalize(alias).split())) < PRAISE_NAME_LEAST
            ):
                raise ValueError(
                    f"[praise] aliases: names of {PRAISE_NAME_LEAST} or more Latin letters or "
                    f'digits (e.g. "vez"), got {alias!r}'
                )
        object.__setattr__(self, "aliases", tuple(a.strip() for a in aliases))
        _reaction("praise_emoji", self.praise_emoji)
        _reaction("insult_emoji", self.insult_emoji)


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
    odds: OddsConfig = field(default_factory=OddsConfig)
    parlays: ParlaysConfig = field(default_factory=ParlaysConfig)
    praise: PraiseConfig = field(default_factory=PraiseConfig)
    web: WebConfig = field(default_factory=WebConfig)

    def __post_init__(self) -> None:
        # the page builds and places bets: without betting it has nothing to do
        if self.web.enabled and not self.parlays.enabled:
            raise ValueError(
                "[web] enabled: the bet page needs betting on too ([parlays] enabled = true)"
            )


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
        # 0 would refuse every slip / leave no odds fresh / void games at puck drop
        "parlays.max_open",
        "parlays.bet_max_age_minutes",
        "parlays.void_after_hours",
        "parlays.same_game_factor",  # 0 would make a same game parlay pay nothing
        # 0 would leave no budget / call the odds source non-stop
        "odds.requests_per_month",
        "odds.min_refresh_minutes",
        "odds.props_credits_per_day",  # 0 would refuse every props call: prop_markets = [] does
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
    # a slip has 1 leg (a game or player bet) up to MAX_LEGS
    "parlays.max_legs": (1, MAX_LEGS),
    # props are posted the day of the game: farther ahead only spends credits
    "odds.props_hours_before": (1, 48),
    "praise.context_messages": (0, MAX_PRAISE_CONTEXT),
    "web.port": (1, 65_535),
    # an unplaced slip's link: a week at most (a slip's games are days away at most)
    "web.link_hours": (1, 168),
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
    for key, variable in ENV_ONLY.get(where, {}).items():
        if key in data:
            raise ValueError(f"[{where}] {key}: put it in .env as {variable}, not in config.toml")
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
    config.toml says) / VIRUSTOTAL_API_KEY (overrides [virustotal] api_key) /
    ODDS_API_KEY ([odds] api_key: environment only) / VEZINA_WEB_HOST
    (overrides [web] host: the container listens on its own interface) /
    SERVER_NAME / INVITE_LINK (override [bot] server_name / invite_link).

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
        built["bot"] = replace(built["bot"], guild_id=int(gid))
    if db_path := env.get("VEZINA_DB_PATH", "").strip():
        built["bot"] = replace(built["bot"], db_path=db_path)
    if vt_key := env.get("VIRUSTOTAL_API_KEY", "").strip():
        built["virustotal"] = replace(built["virustotal"], api_key=vt_key)
    if odds_key := env.get("ODDS_API_KEY", "").strip():
        built["odds"] = replace(built["odds"], api_key=odds_key)
    if web_host := env.get("VEZINA_WEB_HOST", "").strip():
        built["web"] = replace(built["web"], host=web_host)
    if server_name := env.get("SERVER_NAME", "").strip():
        built["bot"] = replace(built["bot"], server_name=server_name)
    if invite_link := env.get("INVITE_LINK", "").strip():
        built["bot"] = replace(built["bot"], invite_link=invite_link)
    config = Config(token=env.get("DISCORD_TOKEN", ""), **built)
    odds_cache_path(config)  # raises when the odds cache would be the main database
    return config
