"""Which links VirusTotal is never asked about (vezina.moderation.virustotal). Pure.

`is_skipped`: sites members link all day (SKIP_DOMAINS, their subdomains too),
a few hosts exactly (SKIP_HOSTS), GitHub's own pages but not the files
uploaded there (GITHUB_HOSTS), and Discord CDN files but programs, archives,
documents and web pages (`risky_file`); a configured `[virustotal]
skip_domains` entry first.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import parse_qsl, urlsplit

from vezina.config import TWITTER_PROXIES
from vezina.linkfix.rewrite import EMBED_PROXIES
from vezina.moderation.detectors import domain_matches
from vezina.moderation.filetypes import (
    ARCHIVE_EXTENSIONS,
    EXECUTABLE_EXTENSIONS,
    OLE_DOCUMENT_EXTENSIONS,
    ZIP_DOCUMENT_EXTENSIONS,
    last_extension,
)
from vezina.moderation.unmask import host_of, unquote_layers

# NHL clubs' own domains. Team sites live under nhl.com/<team>; these are the
# clubs' vanity domains, each checked to redirect there (Dec 2026). Only
# verified ones: a listed domain that lapsed could be bought by anyone.
NHL_TEAM_DOMAINS = (
    "anaheimducks.com",
    "arizonacoyotes.com",
    "bostonbruins.com",
    "sabres.com",
    "buffalosabres.com",
    "calgaryflames.com",
    "carolinahurricanes.com",
    "chicagoblackhawks.com",
    "blackhawks.com",
    "coloradoavalanche.com",
    "bluejackets.com",
    "dallasstars.com",
    "detroitredwings.com",
    "edmontonoilers.com",
    "floridapanthers.com",
    "lakings.com",
    "wild.com",
    "canadiens.com",
    "nashvillepredators.com",
    "newjerseydevils.com",
    "newyorkislanders.com",
    "newyorkrangers.com",
    "nyrangers.com",
    "ottawasenators.com",
    "senators.com",
    "philadelphiaflyers.com",
    "pittsburghpenguins.com",
    "sanjosesharks.com",
    "sjsharks.com",
    "seattlekraken.com",
    "stlouisblues.com",
    "stlblues.com",
    "tampabaylightning.com",
    "mapleleafs.com",
    "torontomapleleafs.com",
    "utahhockeyclub.com",
    "utahmammoth.com",
    "canucks.com",
    "vancouvercanucks.com",
    "vegasgoldenknights.com",
    "washingtoncapitals.com",
    "winnipegjets.com",
)

# Embed fixers members post themselves (they re-serve a post from the site
# it's on so Discord previews it), beyond the link fixer's own proxies. Checked
# to point at the fixer projects (Dec 2026); the joke ones are vxtwitter's and
# FxEmbed's aliases. Not instagramez.com (redirects to an ad network) or the
# parked fxreddit.com / dead ddinstagram.com.
EMBED_FIXER_DOMAINS = (
    "fxtwitter.com",
    "fixupx.com",
    "twittpr.com",
    "girlcockx.com",
    "vxtwitter.com",
    "fixvx.com",
    "stupidpenisx.com",
    "furryfeetx.com",
    "kkinstagram.com",
    "vxinstagram.com",
    "uuinstagram.com",
    "tnktok.com",
    "vxtiktok.com",
    "tiktxk.com",
    "bskx.app",
    "fxbsky.app",
    "bskye.app",
    "vxreddit.com",
    "rxddit.com",
)

# Sites members link all day that are safe to skip (their subdomains too), and
# the link fixer's hosts (originals and its embed proxies).
SKIP_DOMAINS = frozenset(
    {
        # Discord (not its CDN: DISCORD_CDN_DOMAINS), GIFs, social media
        "discord.com",
        "discord.gg",
        "tenor.com",
        "giphy.com",
        "gfycat.com",
        "imgur.com",
        "streamable.com",
        "youtube.com",
        "youtu.be",
        "twitch.tv",
        "twitter.com",
        "x.com",
        "bsky.app",
        "reddit.com",
        "redd.it",
        "instagram.com",
        "tiktok.com",
        "facebook.com",
        "fb.com",
        "fb.watch",
        "threads.net",
        "threads.com",
        "bsky.social",
        "mastodon.social",
        "linkedin.com",
        "pinterest.com",
        "snapchat.com",
        # (no link shorteners such as t.co or bit.ly: they lead anywhere)
        # hockey, first party: leagues and governing bodies
        "nhl.com",
        "nhle.com",
        "nhl.tv",
        "nhlpa.com",
        "thepwhl.com",
        "theahl.com",
        "echl.com",
        "chl.ca",
        "ontariohockeyleague.com",
        "whl.ca",
        "theqmjhl.ca",
        "lhjmq.qc.ca",
        "iihf.com",
        "hockeycanada.ca",
        "usahockey.com",
        "hhof.com",
        *NHL_TEAM_DOMAINS,
        # hockey media
        "sportsnet.ca",
        "tsn.ca",
        "espn.com",
        "theathletic.com",
        "thescore.com",
        "dailyfaceoff.com",
        "puckpedia.com",
        "capwages.com",
        "hockey-reference.com",
        "naturalstattrick.com",
        "moneypuck.com",
        "eliteprospects.com",
        "foxsports.com",
        "nbcsports.com",
        "si.com",
        "bleacherreport.com",
        # news and everyday sites
        "nytimes.com",
        "cbc.ca",
        "apnews.com",
        "reuters.com",
        "bbc.co.uk",
        "theguardian.com",
        "cnn.com",
        "usatoday.com",
        "yahoo.com",
        "wikipedia.org",
        "apple.com",
        "spotify.com",
        "imdb.com",
        *EMBED_FIXER_DOMAINS,
        *TWITTER_PROXIES,
        *EMBED_PROXIES,
        *(proxy for proxy, _ in EMBED_PROXIES.values()),
    }
)

# Hosts skipped exactly, not their subdomains: Google's, Tumblr's and
# Discord's old domain's own pages. Google's subdomains such as docs, sites,
# drive and forms serve anyone's pages and files, and every Tumblr blog
# (`<name>.tumblr.com`) is its owner's HTML, so they are looked up; so are
# Google's redirects' destinations (`google.com/url?q=...`, vezina.moderation.nested).
SKIP_HOSTS = frozenset(
    {
        "google.com",
        "www.google.com",
        "news.google.com",
        "maps.google.com",
        "tumblr.com",
        "www.tumblr.com",
        "discordapp.com",
        "www.discordapp.com",
    }
)

# Discord's CDN (cdn.discordapp.com, media.discordapp.net, images-ext-1...)
# serves anyone's uploads: a file there is looked up when its name is a
# program, archive, document, web page or has no extension (RISKY_FILE_EXTENSIONS);
# images and videos, nearly all of them, are skipped (each upload is a new URL:
# looking them all up would spend the quota).
DISCORD_CDN_DOMAINS = frozenset({"discordapp.com", "discordapp.net"})
RISKY_FILE_EXTENSIONS = (
    EXECUTABLE_EXTENSIONS
    | ARCHIVE_EXTENSIONS
    | ZIP_DOCUMENT_EXTENSIONS
    | OLE_DOCUMENT_EXTENSIONS
    | frozenset(
        {".pdf", ".rtf", ".html", ".htm", ".xhtml", ".shtml", ".mht", ".mhtml", ".svg", ".svgz"}
    )
)

# GitHub's own pages and its repositories' (code, issues) are skipped; files
# anyone uploads there are looked up: release downloads, raw files and source
# archives (`/<owner>/<repo>/releases/download/...`, the latest release's
# `/releases/latest/download/...`, `/raw/`, `/archive/`, a `?raw=` blob), issue
# and comment attachments (`/<owner>/<repo>/files/...`, `/user-attachments/...`).
# Its subdomains (gist, codeload, ...) and githubusercontent.com are looked up too.
GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
_GITHUB_FILE_PATH = re.compile(
    r"/(?:user-attachments/|[^/]+/[^/]+/(?:releases/(?:latest/)?download|raw|archive|files)/)",
    re.IGNORECASE,
)


def is_skipped(url: str, extra: Iterable[str] = ()) -> bool:
    """Whether `url` is on a skipped site (or has no host to look up): a
    configured `extra` domain, SKIP_HOSTS, SKIP_DOMAINS, a GitHub page that
    isn't a file (GITHUB_HOSTS) or a Discord CDN file that isn't risky
    (DISCORD_CDN_DOMAINS)."""
    host = host_of(url)
    if not host:
        return True
    if host in SKIP_HOSTS or domain_matches(host, frozenset(extra)) is not None:
        return True
    if host in GITHUB_HOSTS:
        return not _github_file(url)
    if domain_matches(host, DISCORD_CDN_DOMAINS) is not None:
        return not risky_file(url)
    return domain_matches(host, SKIP_DOMAINS) is not None


def _github_file(url: str) -> bool:
    """Whether a github.com `url` serves a file anyone uploaded (GITHUB_HOSTS)."""
    parts = urlsplit(url)
    raw = any(name == "raw" for name, _ in parse_qsl(parts.query, keep_blank_values=True))
    return raw or _GITHUB_FILE_PATH.match(parts.path) is not None


def risky_file(url: str) -> bool:
    """Whether `url`'s file name (its last path segment) has a risky extension
    (RISKY_FILE_EXTENSIONS) or none; False for no file name. A Discord file
    (posted as a link or uploaded) is looked up only then."""
    # "x%252eexe" is x.exe encoded twice
    name = unquote_layers(urlsplit(url).path.rsplit("/", 1)[-1])
    if not name:
        return False
    extension = last_extension(name)
    return not extension or extension in RISKY_FILE_EXTENSIONS
