"""vezina.moderation.impersonation: links pretending to be Discord's."""

import time
from datetime import UTC, datetime, timedelta

import pytest

from vezina.config import ModerationConfig
from vezina.moderation.detectors import (
    CONTENT_DETECTORS,
    MessageInfo,
    Severity,
    UserHistory,
    build_detectors,
    evaluate_edit,
)
from vezina.moderation.impersonation import (
    ALLOWED_THIRD_PARTY,
    OFFICIAL_DOMAINS,
    DiscordLookalikeDetector,
    damerau_levenshtein,
    judge_host,
    registrable_name,
)
from vezina.moderation.wordlists import Wordlists

T0 = datetime(2026, 11, 1, 20, 0, tzinfo=UTC)
EMBEDDED = "embedded official domain"
LOOKALIKE = "lookalike of discord"


def msg(content: str) -> MessageInfo:
    return MessageInfo(
        message_id=1,
        author_id=2,
        channel_id=3,
        content=content,
        attachment_filenames=(),
        created_at=T0,
        account_created_at=T0 - timedelta(days=365),
    )


def check(text: str, detector: DiscordLookalikeDetector | None = None):
    return (detector or DiscordLookalikeDetector()).check(msg(text), UserHistory())


@pytest.mark.parametrize(
    ("host", "why"),
    [
        # rule 2: an official domain with more after it
        ("discord.gg.xyz.cc", EMBEDDED),
        ("discord.com.evil.ru", EMBEDDED),
        ("discordapp.com-gift.ru", EMBEDDED),
        ("cdn.discordapp.com.evil.io", EMBEDDED),
        ("discord.gift-nitro.ru", EMBEDDED),
        ("discord.giftnitro.ru", EMBEDDED),
        ("dis.gd.evil.ru", EMBEDDED),
        # rule 3: "discord" or "discordapp" misspelt
        ("dlscord.com", LOOKALIKE),
        ("disc0rd.gift", LOOKALIKE),
        ("discorcl.gg", LOOKALIKE),
        ("discrod.com", LOOKALIKE),
        ("d1scord-nitro.com", LOOKALIKE),  # the misspelt brand names it, not the bait
        ("dicsord.gift", LOOKALIKE),
        ("discordd.com", LOOKALIKE),
        ("discord-app.com", LOOKALIKE),
        ("discordapp.co", LOOKALIKE),
        ("discord.ru", LOOKALIKE),
        ("discord.co.uk", EMBEDDED),  # discord.co, then more
        ("dlscord.com.br", LOOKALIKE),  # a two-label public suffix
        ("discordapps.com", LOOKALIKE),
        ("x-discord.com", LOOKALIKE),  # not discord.co + "m"
        # every single edit, with or without a "d" first or second
        ("dissord.com", LOOKALIKE),  # a letter changed
        ("fiscord.com", LOOKALIKE),
        ("discore.com", LOOKALIKE),  # discore.gg is a known fake
        ("dicord.com", LOOKALIKE),  # one dropped
        ("iscord.com", LOOKALIKE),
        ("disccord.com", LOOKALIKE),  # one added
        ("discodr.com", LOOKALIKE),  # two swapped
        ("idscord.com", LOOKALIKE),
        ("d1scord.com", LOOKALIKE),
        # two edits, with a "d" first or second
        ("dicsords.com", LOOKALIKE),
        ("dsicrod.com", LOOKALIKE),
        ("discolb.xyz", LOOKALIKE),
        ("xdicsord.com", LOOKALIKE),
        ("discloud.co", LOOKALIKE),  # only Discloud's own domains are allowed
        # real words and names count only as written
        ("discold.ru", LOOKALIKE),  # not "discoid"
        ("dlscard.ru", LOOKALIKE),  # not "discard"
        ("disc0gs.com", LOOKALIKE),  # not "discogs"
        ("discorn.icu", LOOKALIKE),  # not "discom", though rn reads as m
        # rule 4: "discord" (or a lookalike) and a bait word
        ("discord-nitro.com", "discord + 'nitro'"),
        ("discordgift.site", "discord + 'gift'"),
        ("discordgifts.site", "discord + 'gifts'"),
        ("freediscordnitro.xyz", "discord + 'nitro'"),
        ("discrodnitro.com", "discord + 'nitro'"),
        ("discord-c1aim.com", "discord + 'claim'"),
        ("steam-discord-login.ru", "discord + 'steam'"),
        ("discord-nitro.pages.dev", "discord + 'nitro'"),  # shared hosting is a suffix
        ("discord-gift.com", "discord + 'gift'"),
        ("discordnitro.gift", "discord + 'nitro'"),
        ("nitroldicsord.xyz", "discord + 'nitro'"),  # two edits, "d" second
    ],
)
def test_fake_discord_hosts_are_flagged_with_their_reason(host, why):
    assert judge_host(host) == why
    verdict = check(f"free nitro https://{host}/claim")
    assert verdict is not None and verdict.severity is Severity.SECURITY
    assert verdict.detector == "discord_lookalike"
    shown = host.replace(".", "[.]")
    assert verdict.reason == f"pretends to be Discord: `{shown}` ({why})"


@pytest.mark.parametrize(
    "text",
    [
        "https://discord.com/channels/1/2",
        "https://ptb.discord.com/app",
        "https://cdn.discordapp.com/attachments/1/2/x.png",
        "https://media.discordapp.net/attachments/1/2/x.png",
        "join discord.gg/abc",
        "https://discord.gg/abc",
        "https://dis.gd/x",
        "https://discord.gift/abc",
        "https://support.discord.com/hc",
    ],
)
def test_official_domains_and_subdomains_pass(text):
    assert check(text) is None


@pytest.mark.parametrize("host", sorted(OFFICIAL_DOMAINS | ALLOWED_THIRD_PARTY))
def test_official_and_known_third_party_hosts_pass(host):
    assert judge_host(host) is None
    assert check(f"https://{host}/x and https://www.{host}/") is None


@pytest.mark.parametrize(
    "host",
    [
        "record.com",
        # Discordia (the goddess, Discordianism) is a word, not a misspelling:
        # "discord" plus two or more letters is a compound, judged by bait words
        "discordia.org",
        "accord.com",
        "disco.com",
        "scord.io",
        "discard.com",
        "discos.com",
        "discern.net",
        "concord.com",
        "discount.com",
        "discordant.com",
        "mydiscord.com",  # a compound without bait
        "discordsrv.com",
        "paradis.gdansk.pl",  # dis.gd only at a label's start ...
        "dis.gdansk.pl",  # ... followed by a new label or "-"
        "notdiscord.com",
        "freedom.com",
        "discord.example.org",  # a subdomain named discord: the owner's choice
    ],
)
def test_ordinary_names_are_not_flagged(host):
    assert judge_host(host) is None
    assert check(f"see https://{host}/") is None


@pytest.mark.parametrize(
    "host",
    [
        # real words and names within two edits of "discord"
        "discogs.com",
        "www.discogs.com",
        "discours.fr",
        "discorso.it",
        "discom.com",
        "discon.com",
        "discworld.com",
        "clifford.at",
        "discloud.app",  # a Discord bot host
        "discloud.com",
        # two edits without a "d" first or second
        "aiscore.com",
        "iscorp.com",
        "fixcord.gg",
        "mixcord.co",
        "ruscord.net",
        "sipcord.net",
        "viacord.com",
        "missord.com",
        "pillscard.com",
        # further off
        "discover.com",
        "discovery.com",
        "discuss.com",
    ],
)
def test_real_sites_near_discord_are_not_flagged(host):
    assert judge_host(host) is None
    assert check(f"https://{host}/release/1-x") is None
    assert check(f"{host} has it") is None


def test_discloud_app_hosts_users_sites_so_each_is_judged_by_its_own_name():
    """discloud.app itself is fine, but its users' sites (<id>.discloud.app)
    aren't vouched for: a fake Discord name there is still fake."""
    assert judge_host("discloud.app") is None
    assert judge_host("abc123.discloud.app") is None
    assert judge_host("discord-nitro.discloud.app") == "discord + 'nitro'"
    assert judge_host("dlscord.discloud.app") == "lookalike of discord"


@pytest.mark.parametrize("host", ["discogs-nitro.com", "discogs-gift.xyz", "discon-nitro.com"])
def test_a_real_word_near_discord_beside_a_bait_word_is_still_bait(host):
    assert judge_host(host) is not None


def test_homograph_is_flagged():
    cyrillic_o = "disc\u043erd.gg.xyz.cc"
    verdict = check(f"https://{cyrillic_o}/nitro")
    assert verdict is not None and verdict.severity is Severity.SECURITY
    assert verdict.reason == f"pretends to be Discord: `discord[.]gg[.]xyz[.]cc` ({EMBEDDED})"
    # a homograph of discord.com itself folds to the official domain: still fake
    verdict = check("https://disc\u043erd.com/login")
    assert verdict is not None and verdict.severity is Severity.SECURITY
    assert verdict.reason.endswith(f"({LOOKALIKE})")
    punycode = check("https://xn--dicord-4hf.com/x")  # discord.com with a Cyrillic s
    assert punycode is not None and punycode.severity is Severity.SECURITY


def test_disguised_spelling_is_read():
    for text in ("https://discord%2Egg.xyz.cc/a", "https://discord\uff0egg\uff0exyz\uff0ecc/a"):
        verdict = check(text)
        assert verdict is not None and verdict.severity is Severity.SECURITY


@pytest.mark.parametrize(
    ("text", "how"),
    [
        ("is `https://discord.gg.xyz.cc/a` a scam?", "quoted: in code or defanged"),
        ("don't click hxxps://discord.gg.xyz.cc/a", "quoted: in code or defanged"),
        ("careful:\n```\nhttps://discord-nitro.com/a\n```", "quoted: in code or defanged"),
        ("dlscord.com is a scam", "named, not a clickable link"),
    ],
)
def test_quoted_defanged_or_named_is_high(text, how):
    verdict = check(text)
    assert verdict is not None and verdict.severity is Severity.HIGH
    assert verdict.reason.startswith(f"pretends to be Discord ({how}): `")


def test_clickable_copy_beside_a_quoted_one_is_security():
    verdict = check("`dlscord.com` see https://dlscord.com/x")
    assert verdict is not None and verdict.severity is Severity.SECURITY


def test_host_inside_another_urls_query_is_not_a_mention():
    assert check("https://google.com/search?q=discord.gg.xyz.cc") is None


def test_config_allow_extends_the_built_in_list():
    assert check("https://discord-hockey.ca/x") is not None  # a "discord" part
    detector = DiscordLookalikeDetector(["discord-hockey.ca"])
    assert check("https://discord-hockey.ca/x", detector) is None
    assert check("https://api.discord-hockey.ca/x", detector) is None  # subdomains too
    assert check("https://dlscord.com/x", detector) is not None


def test_config_allow_is_validated_and_normalised():
    config = ModerationConfig(discord_lookalike_allow=(" Discord-Hockey.CA. ",))  # type: ignore[arg-type]
    assert config.discord_lookalike_allow == ("discord-hockey.ca",)
    for bad in ("", "not a domain", "nodots", 5):
        with pytest.raises(ValueError, match="discord_lookalike_allow"):
            ModerationConfig(discord_lookalike_allow=(bad,))  # type: ignore[arg-type]


def test_registered_and_rechecked_on_edit():
    lists = Wordlists(severe=frozenset(), report=frozenset(), phishing_domains=frozenset())
    config = ModerationConfig(discord_lookalike_allow=("discord-hockey.ca",))
    detectors = build_detectors(config, lists)
    detector = next(d for d in detectors if d.name == "discord_lookalike")
    assert isinstance(detector, DiscordLookalikeDetector)
    assert "discord-hockey.ca" in detector.allowed
    assert "discord_lookalike" in CONTENT_DETECTORS
    verdicts = evaluate_edit(detectors, msg("edited: https://discord.gg.xyz.cc/a"))
    assert [v.detector for v in verdicts] == ["discord_lookalike"]


def test_registrable_name():
    assert registrable_name("a.b.evil.com") == "evil"
    assert registrable_name("shop.evil.co.uk") == "evil"
    assert registrable_name("me.github.io") == "me"
    assert registrable_name("com") is None
    assert registrable_name("co.uk") is None
    assert registrable_name("1.2.3.4") is None


def test_damerau_levenshtein():
    assert damerau_levenshtein("discord", "discord") == 0
    assert damerau_levenshtein("discrod", "discord") == 1  # a swap is one edit
    assert damerau_levenshtein("disco", "discord") == 2
    assert damerau_levenshtein("", "abc") == 3


def test_cheap_on_long_messages():
    text = " ".join(f"https://site{i}.example/x word discord" for i in range(200))
    detector = DiscordLookalikeDetector()
    start = time.perf_counter()
    assert check(text, detector) is None
    assert time.perf_counter() - start < 0.5


@pytest.mark.parametrize(
    "text",
    ["https://dlscord.com/x?hxxp", "[hxxp](https://dlscord.com/x)", "\\`https://dlscord.com/x\\`"],
)
def test_defang_decoys_beside_a_clickable_link_are_security(text):
    verdict = check(text)
    assert verdict is not None and verdict.severity is Severity.SECURITY, text


@pytest.mark.parametrize(
    "text",
    [
        "see you in the discord.Anyway, go leafs",
        "Discord.js is great",
        "head to our discord.Link in bio",
        "discordapp.Thanks",
        "I'm on discord.it's easier",
        "check out discord.js/discord.py",
        "posted it in discord.so whatever",
    ],
)
def test_a_missing_space_after_discord_is_no_lookalike(text):
    assert check(text) is None


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("dlscord.com is a scam", LOOKALIKE),  # misspelt
        ("discord-nitro.com lol", "discord + 'nitro'"),  # bait
        ("discord.gg.xyz.cc", EMBEDDED),  # embedded official domain
        ("go to d\u0456scord.xyz", LOOKALIKE),  # "discord" with a Cyrillic i
    ],
)
def test_a_fake_written_without_a_scheme_is_still_high(text, why):
    verdict = check(text)
    assert verdict is not None and verdict.severity is Severity.HIGH, text
    assert verdict.reason.endswith(f"({why})")


def test_the_exact_brand_with_a_scheme_is_still_a_lookalike():
    assert judge_host("discord.ru", bare=True) is None
    for text in ("https://discord.ru/x", "`https://discord.ru/x`"):
        verdict = check(text)
        assert verdict is not None and verdict.reason.endswith(f"({LOOKALIKE})"), text
