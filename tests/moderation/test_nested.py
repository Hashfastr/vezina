"""Links nested in a link (vezina.moderation.nested)."""

from urllib.parse import quote

import pytest

from vezina.moderation.nested import (
    NESTED_DEPTH,
    NESTED_MAX,
    nested_signed_cdn_urls,
    nested_urls,
    nests_too_many,
    with_nested_urls,
)
from vezina.moderation.unmask import extract_urls

ATTACHMENT = "https://cdn.discordapp.com/attachments/1/2/setup.exe"
LIVE = f"{ATTACHMENT}?ex=67734b00&is=6771f980&hm=aa"  # signed, as Discord serves it


@pytest.mark.parametrize(
    ("url", "nested"),
    [
        ("https://www.google.com/url?q=https://evil.example/x&sa=D", ["https://evil.example/x"]),
        ("https://www.google.com/url?q=https%3A%2F%2Fevil.example%2Fx", ["https://evil.example/x"]),
        (
            "https://l.facebook.com/l.php?u=https%253A%252F%252Fevil.example",
            ["https://evil.example/"],
        ),
        (
            "https://www.youtube.com/redirect?q=https%3A%2F%2Fevil.example%2Fdl&v=1",
            ["https://evil.example/dl"],
        ),
        # in the path, with the query
        (
            "https://web.archive.org/web/2020/https://evil.example/a?b=1",
            ["https://evil.example/a?b=1"],
        ),
        ("https://r.example/go/https%3A%2F%2Fevil.example%2Fp", ["https://evil.example/p"]),
        # a redirect to a redirect
        (
            "https://r.example/?a=https://r2.example/?b=https%3A%2F%2Fevil.example%2F",
            [
                "https://r2.example/?b=https://evil.example/",
                "https://evil.example/",
            ],
        ),
        ("https://evil.example/plain?x=1&y=evil.example", []),
        # a known redirect's destination without a scheme
        ("https://www.google.com/url?q=evil.example/login", ["https://evil.example/login"]),
        ("https://www.google.com/amp/s/evil.example/login", ["https://evil.example/login"]),
        (
            "https://www.google.com/amp/s/evil.example/a?b=1",
            ["https://evil.example/a?b=1"],
        ),
        ("https://www.youtube.com/redirect?q=evil.example%2Fdl", ["https://evil.example/dl"]),
        ("https://l.facebook.com/l.php?u=evil.example%252Fx", ["https://evil.example/x"]),
        ("https://r.example/?url=www.evil.example", ["https://www.evil.example/"]),
        # read as extract_urls reads text: a bare host isn't a link
        ("https://r.example/?url=evil.example", []),
        # q is a search anywhere but on a redirect page; other parameters aren't read
        ("https://www.google.com/search?q=evil.example/login", []),
        ("https://r.example/?to=evil.example/login", []),
        ("https://r.example/?u=12345", []),
        ("https://r.example/?u=evil.example%20www.other.example", []),
        ("https://www.google.com/amp/evil.example/x", []),  # only /amp/s/ (https)
        (
            "https://evil.example/?self=https://evil.example/?self=x",
            ["https://evil.example/?self=x"],
        ),
    ],
)
def test_nested_urls_finds_redirect_destinations(url, nested):
    assert nested_urls(url) == nested


def test_nested_urls_are_capped():
    many = "&".join(f"u{i}=https://e{i}.example/" for i in range(20))
    assert len(nested_urls(f"https://r.example/?{many}")) == NESTED_MAX
    deep = "https://evil.example/"
    for _ in range(NESTED_DEPTH + 2):
        deep = f"https://r.example/?u={deep.replace('%', '%25').replace(':', '%3A')}"
    assert len(nested_urls(deep)) == NESTED_DEPTH


def _wrapped(url: str, times: int) -> str:
    for _ in range(times):
        url = f"https://www.google.com/url?q={quote(url, safe='')}"
    return url


def test_repeated_decoys_count_once_so_they_cant_hide_the_destination():
    decoys = "&".join(["a=https://x.com/1"] * (NESTED_MAX + 1))
    url = f"https://www.google.com/url?{decoys}&q=https://evil.example/login"
    assert "https://evil.example/login" in nested_urls(url)
    assert not nests_too_many(url)


def test_a_destination_nested_past_the_depth_is_too_many():
    assert nested_urls(_wrapped("https://evil.example/login", NESTED_DEPTH))[-1] == (
        "https://evil.example/login"
    )
    assert not nests_too_many(_wrapped("https://evil.example/login", NESTED_DEPTH))
    deeper = _wrapped("https://evil.example/login", NESTED_DEPTH + 1)
    assert "https://evil.example/login" not in nested_urls(deeper)
    assert nests_too_many(deeper)


def test_nests_too_many_tells_when_nested_urls_stops_short():
    """Decoys before a redirect's real destination: nested_urls reads only
    NESTED_MAX, so the moderation detectors delete such a link (too_many_links)."""
    decoys = "&".join(f"u{i}=https://x.com/{i}" for i in range(NESTED_MAX))
    assert not nests_too_many(f"https://www.google.com/url?{decoys}")
    hidden = f"https://www.google.com/url?{decoys}&q=https://evil.example/login"
    assert "https://evil.example/login" not in nested_urls(hidden)
    assert nests_too_many(hidden)
    assert not nests_too_many("https://www.google.com/url?q=https://evil.example/login")


def test_with_nested_urls_keeps_order_and_dedupes():
    redirect = "https://www.google.com/url?q=https://evil.example/x"
    urls = [redirect, "https://evil.example/x", "https://ok.example/"]
    assert with_nested_urls(urls) == [redirect, "https://evil.example/x", "https://ok.example/"]


def redirect_to(target: str) -> str:
    """A Google redirect to `target` (its query encoded, as Google writes it), as
    `extract_urls` reads it from a message."""
    [url] = extract_urls(f"https://www.google.com/url?q={quote(target, safe='')}")
    return url


def test_nested_signed_cdn_urls_keep_a_nested_attachment_s_signature():
    archived = f"https://web.archive.org/web/2020/{LIVE}"
    assert nested_signed_cdn_urls(redirect_to(LIVE)) == {ATTACHMENT: LIVE}
    assert nested_signed_cdn_urls(archived) == {ATTACHMENT: LIVE}
    assert nested_urls(redirect_to(LIVE)) == [ATTACHMENT]  # checked unsigned
    assert nested_signed_cdn_urls(redirect_to(ATTACHMENT)) == {}
    assert nested_signed_cdn_urls(redirect_to("https://evil.example/x?hm=1")) == {}


def test_nested_signed_cdn_urls_skip_a_signature_cut_short():
    """Unencoded in a redirect's query, `&is=&hm=` are the redirect's own: the
    destination carries `?ex=` only and gets Discord's error page."""
    [cut] = extract_urls(f"https://www.google.com/url?q={LIVE}")
    assert nested_urls(cut) == [ATTACHMENT]
    assert nested_signed_cdn_urls(cut) == {}
