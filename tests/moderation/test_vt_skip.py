"""The sites VirusTotal is never asked about (vezina.moderation.vt_skip)."""

from urllib.parse import urlsplit

import pytest

from vezina.moderation.detectors import domain_matches
from vezina.moderation.vt_skip import SKIP_DOMAINS, is_skipped


@pytest.mark.parametrize(
    "url",
    [
        "https://discord.com/channels/1/2",
        "https://cdn.discordapp.com/attachments/1/x.png",
        "https://media.discordapp.net/x.gif",
        "https://www.youtube.com/watch?v=x",
        "https://youtu.be/x",
        "https://en.wikipedia.org/wiki/Hockey",
        "https://www.nhl.com/oilers",
        "https://old.reddit.com/r/hockey",
        "https://fxtwitter.com/a/status/1",
        "https://fixupx.com/a/status/1",
        "https://kkinstagram.com/p/x",
        "https://bskx.app/profile/a/post/b",
        "https://vm.tnktok.com/x",
        "https://tenor.com/view/x",
        "https://bsky.app/profile/a",
        "https://www.tsn.ca/nhl/x",
        "https://records.nhl.com/x",
        "https://i.imgur.com/x.png",
        "https://www.thepwhl.com/en/stats",
        "https://www.bbc.co.uk/sport/x",
        "https://www.dailyfaceoff.com/teams/x",
        "not a url",
    ],
)
def test_common_sites_are_skipped(url):
    assert is_skipped(url)


@pytest.mark.parametrize(
    "url", ["https://evil.example/", "https://notdiscord.com/x", "https://discord.com.evil.io/"]
)
def test_other_sites_are_checked(url):
    assert not is_skipped(url)


def test_configured_skip_domains():
    assert is_skipped("https://www.hfboards.com/x", ["hfboards.com"])
    assert not is_skipped("https://www.hfboards.com/x")


@pytest.mark.parametrize(
    ("url", "skipped"),
    [
        ("https://www.google.com/search?q=hockey", True),
        ("https://google.com/", True),
        ("https://maps.google.com/x", True),
        ("https://news.google.com/x", True),
        # anyone's pages and files: looked up
        ("https://docs.google.com/forms/d/x/viewform", False),
        ("https://sites.google.com/view/free-nitro", False),
        ("https://drive.google.com/file/d/x/view", False),
        ("https://forms.google.com/x", False),
        ("https://evil.www.google.com.example/", False),
    ],
)
def test_only_google_s_own_pages_are_skipped(url, skipped):
    assert is_skipped(url) is skipped


@pytest.mark.parametrize(
    ("url", "skipped"),
    [
        ("https://www.tumblr.com/dashboard", True),
        ("https://tumblr.com/", True),
        # a blog is its owner's HTML and scripts: looked up
        ("https://claim-nitro.tumblr.com/", False),
        ("https://www.claim-nitro.tumblr.com/", False),
    ],
)
def test_only_tumblr_s_own_pages_are_skipped(url, skipped):
    assert is_skipped(url) is skipped


@pytest.mark.parametrize(
    ("url", "skipped"),
    [
        ("https://discord.com/channels/1/2", True),
        ("https://discord.gg/nhl", True),
        ("https://discordapp.com/invite/nhl", True),
        ("https://www.discordapp.com/channels/1/2", True),
        # images, videos, emojis and avatars on the CDN: skipped
        ("https://cdn.discordapp.com/attachments/1/2/goal.mp4", True),
        ("https://media.discordapp.net/attachments/1/2/a.webp?width=400", True),
        ("https://cdn.discordapp.com/emojis/1.gif?size=48", True),
        ("https://images-ext-1.discordapp.net/external/x/https/a.example/b.jpg", True),
        ("https://cdn.discordapp.com/attachments/1/2/", True),
        # anyone's programs, archives, documents and web pages: looked up
        ("https://cdn.discordapp.com/attachments/1/2/setup.exe", False),
        ("https://cdn.discordapp.com/attachments/1/2/Game.Patch.zip", False),
        ("https://media.discordapp.net/attachments/1/2/free-nitro.html", False),
        ("https://cdn.discordapp.com/attachments/1/2/invoice.pdf", False),
        ("https://cdn.discordapp.com/attachments/1/2/report.docm", False),
        ("https://cdn.discordapp.com/attachments/1/2/run.js", False),
        ("https://cdn.discordapp.com/attachments/1/2/app.apk", False),
        ("https://cdn.discordapp.com/attachments/1/2/payload", False),  # no extension
        ("https://cdn.discordapp.com/attachments/1/2/setup%252Eexe", False),
    ],
)
def test_discord_s_pages_are_skipped_but_not_risky_cdn_files(url, skipped):
    assert is_skipped(url) is skipped


@pytest.mark.parametrize(
    ("url", "skipped"),
    [
        ("https://github.com/", True),
        ("https://github.com/Rapptz/discord.py", True),
        ("https://github.com/Rapptz/discord.py/issues/1", True),
        ("https://github.com/Rapptz/discord.py/blob/master/README.rst", True),
        ("https://www.github.com/Rapptz/discord.py/releases", True),
        # files anyone uploads: looked up
        ("https://github.com/a/b/releases/download/v1/setup.exe", False),
        ("https://github.com/a/b/releases/latest/download/invoice.pdf", False),
        ("https://github.com/a/b/releases/latest", True),  # the release's page
        ("https://github.com/a/b/raw/main/x.ps1", False),
        ("https://github.com/a/b/blob/main/x.ps1?raw=true", False),
        ("https://github.com/a/b/archive/refs/heads/main.zip", False),
        ("https://github.com/a/b/files/123/patch.zip", False),
        ("https://github.com/user-attachments/files/123/patch.zip", False),
        ("https://raw.githubusercontent.com/a/b/main/x.ps1", False),
        ("https://objects.githubusercontent.com/github-production-release-asset/x", False),
        ("https://gist.github.com/a/123", False),
        ("https://codeload.github.com/a/b/zip/refs/heads/main", False),
    ],
)
def test_only_github_s_pages_are_skipped_not_its_files(url, skipped):
    assert is_skipped(url) is skipped


def test_configured_skip_domains_win_over_the_file_rules():
    url = "https://github.com/a/b/releases/download/v1/setup.exe"
    assert is_skipped(url, ["github.com"])
    assert is_skipped("https://cdn.discordapp.com/attachments/1/2/a.exe", ["discordapp.com"])


@pytest.mark.parametrize(
    "url",
    [
        "https://www.facebook.com/x",
        "https://www.threads.com/@nhl",
        "https://www.nhl.com/mapleleafs/news",
        "https://bostonbruins.com/tickets",
        "https://chl.ca/ohl",
        "https://www.thepwhl.com/en/stats",
        "https://vxtwitter.com/a/status/1",
        "https://furryfeetx.com/a/status/1",
        "https://kkinstagram.com/p/abc",
        "https://d.fxtwitter.com/a/status/1",
    ],
)
def test_social_and_first_party_hockey_links_are_never_looked_up(url):
    assert domain_matches(urlsplit(url).hostname or "", SKIP_DOMAINS)


def test_link_shorteners_are_still_looked_up():
    for host in ("t.co", "bit.ly", "tinyurl.com", "islanders.com", "kraken.com", "instagramez.com"):
        assert domain_matches(host, SKIP_DOMAINS) is None
