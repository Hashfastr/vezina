import random
import string
import time
from urllib.parse import urlsplit

import pytest

from vezina.moderation.detectors import domain_matches
from vezina.moderation.piracy import PiracyLinkDetector
from vezina.moderation.unmask import (
    MAX_URLS,
    extract_hostnames,
    extract_urls,
    fold_confusables,
    fold_word_confusables,
    host_forms,
    renormalise_url,
    signed_cdn_urls,
    too_many_urls,
)

PHISHING = frozenset({"discord-gift.com", "dlscord.gift", "discord.com"})


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ɴɪɢ ᴇʀ", "nig er"),  # small capitals
        ("n\u0131g", "nig"),  # Turkish dotless i
        ("🇳🇮🇬", "nig"),  # regional indicators
        (
            "🅽🅸🅶 ⓝⓘⓖ \uff4e\uff49\uff47 \U0001d427\U0001d422\U0001d420",
            "nig nig nig nig",
        ),  # enclosed, fullwidth, mathematical
        ("n\u0456g\u0433\u0435\u0440", "nigrep"),  # Cyrillic
        ("\u039d\u0399\u039a\u0395 \u03bf\u03b9", "nike oi"),  # Greek
        ("đøł ñ", "dol n"),  # strokes and accents
        ("n\u00adi\u200bg\u2060", "nig"),  # invisible characters
        ("Plain ASCII", "plain ascii"),
    ],
)
def test_fold_confusables(text, expected):
    assert fold_confusables(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "https://disc%6Frd-gift.com/x",  # percent-encoded host
        "https://disc%256Frd-gift.com/x",  # encoded twice
        "https://discord-gift\u3002com/x",  # ideographic full stop
        "https://discord-gift\uff0ecom/x",  # fullwidth full stop
        "https://discord-gift\uff61com/x",  # halfwidth ideographic full stop
        "https://disc\u00adord-gift.com/x",  # soft hyphen
        "https://disc\u200bord-gi\ufeffft.com/x",  # zero-width space, BOM
        "https://\uff44\uff49\uff53\uff43\uff4f\uff52\uff44-gift.com/x",  # fullwidth letters
        "HTTPS://DISCORD-GIFT.COM./x",  # uppercase, trailing dot
        "https://discord.com@discord-gift.com/x",  # userinfo
        "https:\\\\discord-gift.com\\x",  # backslashes
        "hxxps://discord-gift.com/x",
        "[discord.com](https://discord-gift.com/x)",
        "<https://discord-gift.com/x>",
        "go to \uff44\uff49\uff53\uff43\uff4f\uff52\uff44-gift\uff0ecom",  # bare
        "free nitro: dlscord\u3002gift",
        # default-ignorable, not Cf: UTS-46 drops them, so a browser does too
        "https://disc\u034ford-gift.com/x",  # combining grapheme joiner
        "https://disc\ufe0ford-gift.com/x",  # variation selector 16
        "https://disc\U000e0100ord-gift.com/x",  # variation selector 17
        "https://disc\u180bord-gift.com/x",  # Mongolian free variation selector
        "https://disc\u17b4ord-gift.com/x",  # Khmer inherent vowel
        "https://disc\u3164ord-gift.com/x",  # Hangul filler
    ],
)
def test_obfuscated_hosts_match_the_list(text):
    assert any(domain_matches(h, PHISHING) for h in extract_hostnames(text)), text


@pytest.mark.parametrize("char", ["\u034f", "\ufe0f", "\U000e0100", "\u180b", "\u3164", "\uffa0"])
def test_ignorable_characters_vanish_from_urls(char):
    """The URL is the one a browser opens: a banned or VirusTotal-flagged link
    can't come back as a 'new' one with an invisible character in its host."""
    url = f"https://steamcommu{char}nlty.com/x"
    assert extract_urls(url) == ["https://steamcommunlty.com/x"]
    assert "steamcommunlty.com" in extract_hostnames(url)


def test_homographs_and_punycode_fold_to_the_latin_domain():
    cyrillic = "https://d\u0456scord.com/login"
    assert {"d\u0456scord.com", "xn--dscord-pvf.com", "discord.com"} <= extract_hostnames(cyrillic)
    punycode = extract_hostnames("https://xn--dscord-pvf.com/login")
    assert {"d\u0456scord.com", "discord.com"} <= punycode
    assert host_forms("evil.com") == {"evil.com"}


@pytest.mark.parametrize(
    ("host", "ip"),
    [("3232235777", "192.168.1.1"), ("0x7f.1", "127.0.0.1"), ("0177.0.0.01", "127.0.0.1")],
)
def test_numeric_ipv4_hosts_are_dotted(host, ip):
    assert extract_hostnames(f"http://{host}/x") == {ip}
    assert extract_urls(f"http://{host}/x") == [f"http://{ip}/x"]


def test_extract_hostnames_keeps_plain_behaviour():
    text = "see [steam](https://Login.Example.com:443/a?b) or bare evil.ru, and <http://u@x.io>"
    assert extract_hostnames(text) == {"login.example.com", "evil.ru", "x.io"}
    assert extract_hostnames("-evil.com- and a..b.io x.1 y.c0m") == {"evil.com", "b.io", "y.c0m"}
    assert extract_hostnames("100% sure, 3.5 goals, e.g. this") == set()


def test_extract_urls_normalises_like_a_browser():
    text = (
        "hxxps://Disc%6Frd-Gift\u3002com\\Claim?code=AbC#frag "
        "[x](https://user:pw@EVIL.com.:443/Path) <https://d\u0456scord.com> "
        "discord.gg/AbCd, www.example.org. and https://evil.com:8080/ü"
    )
    assert extract_urls(text) == [
        "https://discord-gift.com/Claim?code=AbC",
        "https://evil.com/Path",
        "https://xn--dscord-pvf.com/",
        "https://discord.gg/AbCd",
        "https://www.example.org/",
        "https://evil.com:8080/%C3%BC",
    ]


@pytest.mark.parametrize(
    "text", ["plain evil.com", "and/or 1.5/10 e.g./x", "a.b/", "https://", "https://evil%2Fcom/"]
)
def test_extract_urls_skips_non_links(text):
    assert extract_urls(text) == []


def test_extract_urls_dedupes_in_order_and_caps():
    assert extract_urls("https://a.com/x HTTPS://A.COM/x a.com/x https://b.com") == [
        "https://a.com/x",
        "https://b.com/",
    ]
    many = " ".join(f"https://site{i}.com/" for i in range(MAX_URLS + 5))
    assert len(extract_urls(many)) == MAX_URLS
    assert extract_urls(many, limit=3) == [f"https://site{i}.com/" for i in range(3)]


def test_extract_urls_has_no_small_cap_for_decoys_to_fill():
    decoys = " ".join(f"https://www.google.com/{i}" for i in range(20))
    assert extract_urls(f"{decoys} https://evil.com/x")[-1] == "https://evil.com/x"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # userinfo runs to the last "@" before the path: the browser goes to evil.com
        ("https://www.google.com'@evil.com/", "https://evil.com/"),
        ('https://www.google.com"@evil.com/x', "https://evil.com/x"),
        ("https://google.com:443@evil.com/a", "https://evil.com/a"),
        ("https://user:pw@evil.com:8080/a", "https://evil.com:8080/a"),
        ("https://www.google.com(@evil.com/", "https://evil.com/"),
        ("https://google.com](x)@evil.com", "https://evil.com/"),
        ("<https://google.com>@evil.com", "https://evil.com/"),
        # "?" and "#" end the authority: the browser goes to google.com
        ("https://google.com?@evil.com/", "https://google.com/?@evil.com/"),
        ("https://google.com#@evil.com/", "https://google.com/"),
        ("https://[2001:DB8::1]/p", "https://[2001:db8::1]/p"),
        ("https://[2001:db8::1]:443/p", "https://[2001:db8::1]/p"),
        ("https://[2001:db8::1]:8443", "https://[2001:db8::1]:8443/"),
        ("https://evil.com\\setup.exe", "https://evil.com/setup.exe"),
        ("[click](https://evil.com/a)", "https://evil.com/a"),
        ("[https://google.com/](https://evil.com/a)", "https://evil.com/a"),
        ("(see https://evil.com/a).", "https://evil.com/a"),
        ("'https://evil.com/a'!", "https://evil.com/a"),
        ("`https://evil.com/a`", "https://evil.com/a"),
        ("https://en.wikipedia.org/wiki/Foo_(bar)", "https://en.wikipedia.org/wiki/Foo_(bar)"),
        ("(https://en.wikipedia.org/wiki/Foo_(bar))", "https://en.wikipedia.org/wiki/Foo_(bar)"),
        # markdown may cut the autolink short: both readings are kept
        ("||https://evil.com||@google.com", "https://evil.com/"),
        ("**https://evil.com**@google.com", "https://evil.com/"),
        ("||https://google.com||https://evil.com/x", "https://evil.com/x"),
        ("__https://evil.com__@google.com", "https://evil.com/"),
        ("~~https://evil.com~~@google.com", "https://evil.com/"),
        ("**see:https://evil.com**@google.com", "https://evil.com/"),
    ],
)
def test_extract_urls_reads_the_host_the_browser_opens(text, expected):
    urls = extract_urls(text)
    assert expected in urls, urls
    host = urlsplit(expected).hostname
    assert host in extract_hostnames(text)  # the same host as the URL path


def test_extract_urls_keeps_one_url_per_link():
    assert extract_urls("[https://my.site/p](https://my.site/p)") == ["https://my.site/p"]
    # nothing before the scheme opens markdown: Discord links the whole run
    assert extract_urls("https://www.google.com'@evil.com/") == ["https://evil.com/"]
    assert extract_urls('"https://www.google.com"@evil.com/') == [
        "https://evil.com/",
        "https://www.google.com/",  # as the quote might cut it: skip-listed anyway
    ]


@pytest.mark.parametrize(
    "text",
    [
        "https://web.archive.org/web/*/https://evil.com/*",
        "https://web.archive.org/web/2020*/evil.com/x*",
        "https://web.archive.org/web/'https://evil.com/'",
        "https://my_site.example/a_b~c",
    ],
)
def test_extract_urls_reads_one_link_when_nothing_opens_markdown_before_it(text):
    # Discord's autolink runs to whitespace: the pieces after its scheme are its path
    assert len(extract_urls(text)) == 1


def test_extract_urls_schemed_only_skips_bare_links():
    text = "evil.com/x www.bad.com https://www.google.com'@evil.com/ ||https://a.com||@b.com"
    assert extract_urls(text, schemed_only=True) == [
        "https://evil.com/",
        "https://b.com/",
        "https://a.com/",
    ]


@pytest.mark.parametrize(
    "text", ["https://google.com%40evil.com/", "https://[nope]/p", "https://[fe80::1%25eth0]/"]
)
def test_extract_urls_skips_hosts_no_browser_opens(text):
    assert extract_urls(text) == []


def test_piracy_domains_match_obfuscated_links():
    detector = PiracyLinkDetector(["streameast.ga"])
    assert detector.find("watch at https://str%65ameast\uff0ega/live") == "streameast.ga"
    assert detector.find("hxxps://v2.STREAMEAST.ga./x") == "streameast.ga"


@pytest.mark.parametrize(
    "text",
    [
        "\u0430." * 2000,  # Cyrillic labels
        "\u3002a" * 2000,
        "%41." * 1000,
        "https://" * 500,
        "x\u200b." * 2000,
        ("\u0430" * 3 + ".") * 1000,
        "](https://" * 400,
        "[a](https://x" * 300,
        "https://x/" + ")" * 4000,
        "(" * 2000 + "https://x" + ")" * 1990,
        "https://" + "a@" * 2000,
        "https://[" * 400,
        "|https://a.com" * 280,
    ],
)
def test_unmask_is_linear_on_adversarial_text(text):
    start = time.perf_counter()
    extract_hostnames(text)
    extract_urls(text)
    assert time.perf_counter() - start < 0.1


def test_overlong_unicode_label_does_no_punycode_work():
    # CPython punycode is O(length x distinct characters): ~1 s for this host
    huge = "".join(chr(0x4E00 + i) for i in range(2000)) + ".com"
    extract_hostnames.cache_clear()
    for text in (huge, f"https://{huge}/x", f"{huge}/x", f"https://xn--{'a' * 3000}.com/"):
        start = time.perf_counter()
        hosts = extract_hostnames(text)
        urls = extract_urls(text)
        assert time.perf_counter() - start < 0.05, text[-20:]
        assert hosts == frozenset() and urls == [], text[-20:]


def test_dns_limits_keep_the_domain_after_overlong_labels():
    sentence = "\u7f51\u7ad9" * 40  # CJK prose has no spaces before "\u3002evil.com"
    assert extract_hostnames(f"{sentence}\u3002evil.com") == {"evil.com"}
    assert extract_urls(f"https://{'a' * 64}.evil.com/x") == ["https://evil.com/x"]
    deep = "a." * 200 + "evil.com"  # over 253 characters: the right-hand labels stay
    (host,) = extract_hostnames(f"https://{deep}/")
    assert host.endswith(".evil.com") and len(host) <= 253


def test_extract_hostnames_is_cached_per_text():
    text = "see https://cached-example.com/x"
    assert extract_hostnames(text) is extract_hostnames(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("\u0440\u0430\u043a\u0443", "\u0440\u0430\u043a\u0443"),  # Russian word: kept
        (
            "\u039a\u03b1\u03bb\u03b7\u03bc\u03ad\u03c1\u03b1",
            "\u03ba\u03b1\u03bb\u03b7\u03bc\u03b5\u03c1\u03b1",
        ),
        (
            "n\u0456gg\u0435r \u0440\u0430\u043a\u0443",
            "nigger \u0440\u0430\u043a\u0443",
        ),  # only the mixed token
        ("n \u0456 g", "n i g"),  # lone letters
        ("\u0455\u04bb\u0456\u0442", "shit"),  # letters no Russian word uses
        (
            "\u0274\u026a\u0262 \U0001f1f3\U0001f1ee \uff4e\uff49",
            "nig ni ni",
        ),  # non-Cyrillic: always
        ("\u0274\u0456\u0262", "nig"),  # small capitals are Latin, so this token mixes
    ],
)
def test_fold_word_confusables_only_folds_disguised_latin(text, expected):
    assert fold_word_confusables(text) == expected


def test_extract_urls_keeps_the_bracket_of_an_ipv6_host_but_not_markdowns():
    assert extract_urls("https://[2001:DB8:0::1]") == ["https://[2001:db8::1]/"]
    assert extract_urls("[https://evil.com]") == ["https://evil.com/"]
    assert extract_urls("(see https://x.com/a_(b))") == ["https://x.com/a_(b)"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://evil.com/x/../payload", "https://evil.com/payload"),
        ("https://evil.com/./payload", "https://evil.com/payload"),
        ("https://evil.com/%2e/payload", "https://evil.com/payload"),
        ("https://evil.com/x/%2E%2E/payload", "https://evil.com/payload"),
        ("https://evil.com/x/.%2e/payload", "https://evil.com/payload"),
        ("https://evil.com/../../payload", "https://evil.com/payload"),
        ("https://evil.com/a/b/..?q", "https://evil.com/a/?q"),  # a last ".." keeps "/"
        ("https://evil.com/a/.#x", "https://evil.com/a/"),
        ("https://evil.com\\x\\..\\payload", "https://evil.com/payload"),
        ("evil.com/x/../payload", "https://evil.com/payload"),
        # the query keeps its dots; "..." and ".x" are names, not dot segments
        ("https://evil.com/a/../b?to=/../c", "https://evil.com/b?to=/../c"),
        ("https://evil.com/.../.x/payload", "https://evil.com/.../.x/payload"),
    ],
)
def test_extract_urls_resolves_dot_segments_like_a_browser(text, expected):
    assert extract_urls(text) == [expected]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "https://cdn.discordapp.com/attachments/1/2/setup.exe?ex=6a1b&is=6a0a&hm=9f3c&",
            "https://cdn.discordapp.com/attachments/1/2/setup.exe",
        ),
        (
            "https://media.discordapp.net/attachments/1/2/a.png?ex=1&is=2&hm=3&width=400",
            "https://media.discordapp.net/attachments/1/2/a.png?width=400",
        ),
        # only Discord's CDN: elsewhere the parameters are the site's own
        ("https://evil.com/x?ex=1&is=2&hm=3", "https://evil.com/x?ex=1&is=2&hm=3"),
    ],
)
def test_extract_urls_drops_discord_cdn_signatures(text, expected):
    assert extract_urls(text) == [expected]


def test_extract_urls_keep_signatures_keeps_discord_cdn_signatures():
    text = "hxxps://CDN.discordapp.com/attachments/1/2/./setup.exe?ex=6a1b&is=6a0a&hm=9f3c#x"
    signed = "https://cdn.discordapp.com/attachments/1/2/setup.exe?ex=6a1b&is=6a0a&hm=9f3c"
    assert extract_urls(text, keep_signatures=True) == [signed]


def test_signed_cdn_urls_maps_each_file_to_its_last_signed_link():
    file = "https://cdn.discordapp.com/attachments/1/2/setup.exe"
    text = (
        f"{file}?ex=1&is=2&hm=old and {file}?ex=5&is=6&hm=new "
        f"https://media.discordapp.net/attachments/1/2/a.zip?ex=1&is=2&hm=3&width=400 "
        f"{file.replace('setup', 'unsigned')} https://evil.com/x?ex=1&is=2&hm=3"
    )
    assert signed_cdn_urls(text) == {
        file: f"{file}?ex=5&is=6&hm=new",
        "https://media.discordapp.net/attachments/1/2/a.zip?width=400": (
            "https://media.discordapp.net/attachments/1/2/a.zip?ex=1&is=2&hm=3&width=400"
        ),
    }
    # each key is what extract_urls writes for the link
    assert set(signed_cdn_urls(text)) <= set(extract_urls(text))


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        # forms of an older extract_urls
        ("https://files.example/abc/./malware.zip", "https://files.example/abc/malware.zip"),
        ("https://evil.com/x/%2e%2e/payload", "https://evil.com/payload"),
        (
            "https://cdn.discordapp.com/attachments/1/2/a.exe?ex=1&is=2&hm=3",
            "https://cdn.discordapp.com/attachments/1/2/a.exe",
        ),
        # today's forms stay as they are
        ("https://xn--strae-oqa.de/x", "https://xn--strae-oqa.de/x"),
        ("https://strasse.de/x", "https://strasse.de/x"),
        ("https://[2001:db8::1]/a?b=%20c", "https://[2001:db8::1]/a?b=%20c"),
        ("http://evil.com:8080/a_(b)", "http://evil.com:8080/a_(b)"),
        ("not a url", None),
    ],
)
def test_renormalise_url_writes_a_stored_url_in_today_s_form(stored, expected):
    assert renormalise_url(stored) == expected


@pytest.mark.parametrize(
    "text",
    [
        "https://EVIL.com/a/../b?q=1",
        "hxxps://disc%6Frd-gift。com\\x",
        "https://straße.de/x/é",
        "evil.com/x/../payload",
        "https://cdn.discordapp.com/attachments/1/2/a.zip?ex=1&is=2&hm=3",
    ],
)
def test_renormalise_url_leaves_extract_urls_output_alone(text):
    (url,) = extract_urls(text)
    assert renormalise_url(url) == url


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # UTS-46 non-transitional (browsers): sharp s and final sigma stay
        ("https://straße.de/x", "https://xn--strae-oqa.de/x"),
        ("https://STRAẞE.de/x", "https://xn--strae-oqa.de/x"),
        ("https://xn--strae-oqa.de/x", "https://xn--strae-oqa.de/x"),
        ("https://evil\u03c2.com/", "https://xn--evil-jod.com/"),
        ("https://EVIL\u03a3.com/", "https://xn--evil-ood.com/"),  # capital sigma is sigma
    ],
)
def test_hosts_are_lowercased_as_a_browser_does(text, expected):
    assert extract_urls(text) == [expected]


def test_hostnames_keep_sharp_s_and_also_fold_it_for_lists():
    assert {"xn--strae-oqa.de", "strasse.de"} <= extract_hostnames("https://straße.de/x")


@pytest.mark.parametrize(
    ("text", "host"),
    [
        # Python splits at NEL and the C0 separators, Discord's client
        # (ECMAScript whitespace) doesn't: "nhl.com<NEL>" is userinfo then
        ("https://nhl.com\x85@evil.com/", "evil.com"),
        ("https://nhl.com\x1c@evil.com/", "evil.com"),
        ("https://nhl.com\x1f@evil.com/", "evil.com"),
        ("https://nhl.com%C2%85@evil.com/", "evil.com"),
        # ECMAScript splits at U+FEFF, which Python drops as invisible
        ("https://evil.com\ufeff.youtube.com", "evil.com"),
        ("https://evil.com\ufeff.youtube.com", "evil.com.youtube.com"),
    ],
)
def test_every_whitespace_reading_of_a_link_is_read(text, host):
    assert f"https://{host}/" in extract_urls(text)
    assert host in extract_hostnames(text)


def test_a_whitespace_reading_makes_no_host_of_a_separator():
    urls = extract_urls("https://evil.com\x85/x and https://ok.com\x1c.evil.com/")
    assert urls == ["https://evil.com/", "https://ok.com/"]  # no "evil.com%c2%85" host
    assert extract_urls("plain text\x85more text\ufeffhere") == []


def test_too_many_urls_tells_when_extract_urls_stops_short():
    at_cap = " ".join(f"x.com/{i}" for i in range(MAX_URLS))
    assert not too_many_urls(at_cap)
    assert too_many_urls(f"{at_cap} https://evil.example/login")
    assert not too_many_urls(f"{at_cap} x.com/0 x.com/1")  # repeats are one link each


@pytest.mark.parametrize(
    ("text", "urls"),
    [
        # vezina-rug: a bare link isn't autolinked, so "_" doesn't end it
        (
            "bets.example.com/w-_EQBQq_k_g-H0SGNh1xA",
            ["https://bets.example.com/w-_EQBQq_k_g-H0SGNh1xA"],
        ),
        ("bets.example.com/_EQBQq", ["https://bets.example.com/_EQBQq"]),  # was dropped
        ("evil.com/a_b?c_d=e_f", ["https://evil.com/a_b?c_d=e_f"]),
        ("bets.example.com/abc_", ["https://bets.example.com/abc_"]),  # its own last "_"
        ("see bets.example.com/abc_.", ["https://bets.example.com/abc_"]),
        ("**bets.example.com/abc_**", ["https://bets.example.com/abc_"]),
        ("look: x.com/a_b_c and _d.com/e_", ["https://x.com/a_b_c", "https://d.com/e"]),
        ("**evil.com/a_b**", ["https://evil.com/a_b"]),
        ("__evil.com/a_b__", ["https://evil.com/a_b"]),
        ("_evil.com/x_", ["https://evil.com/x"]),  # italics
        ("https://my_host.example.com/a_b?q=x_y", ["https://my_host.example.com/a_b?q=x_y"]),
        ("https://bets.example.com/w-_EQ_k", ["https://bets.example.com/w-_EQ_k"]),
        # a "_" piece naming another host is still read
        ("nhl.com/x_evil.com/y", ["https://nhl.com/x_evil.com/y", "https://evil.com/y"]),
        ("nhl.com/x_https://evil.com/y", ["https://evil.com/y", "https://nhl.com/x"]),
    ],
)
def test_extract_urls_keeps_underscores_in_bare_links(text, urls):
    assert extract_urls(text) == urls


def test_extract_urls_keeps_every_link_token_whole():
    """vezina-rug: web.links tokens are token_urlsafe, often holding "_"."""
    rng = random.Random(0)
    alphabet = string.ascii_letters + string.digits + "-_"
    for _ in range(500):
        token = "".join(rng.choice(alphabet) for _ in range(22))
        for text in (f"bets.example.com/{token}", f"https://bets.example.com/{token}"):
            assert extract_urls(text) == [f"https://bets.example.com/{token}"], text


@pytest.mark.parametrize(
    ("text", "urls"),
    [
        ("https://x.com/t_", ["https://x.com/t_"]),  # Discord's autolink keeps it
        ("_https://x.com/t_", ["https://x.com/t"]),  # italics
        ("__https://x.com/a_b__", ["https://x.com/a_b"]),
        ("**https://x.com/a_**", ["https://x.com/a_"]),
        ("~~evil.com/x~~", ["https://evil.com/x"]),
        ("evil.com/~user/x", ["https://evil.com/~user/x"]),
        ("evil.com/a*b", ["https://evil.com/a*b"]),
    ],
)
def test_extract_urls_keeps_emphasis_characters_markdown_does_not_open(text, urls):
    assert extract_urls(text) == urls
