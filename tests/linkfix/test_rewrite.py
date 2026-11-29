import pytest

from vezina.linkfix.rewrite import (
    clean_url,
    find_links,
    reply_text,
    rewrite_content,
    twitter_overrides,
)


@pytest.mark.parametrize(
    "url,expected",
    [
        # embed proxies
        ("https://x.com/user/status/123", "https://fxtwitter.com/user/status/123"),
        ("https://twitter.com/user/status/123?s=20&t=abc", "https://fxtwitter.com/user/status/123"),
        (
            "https://mobile.twitter.com/user/status/123/photo/1",
            "https://fxtwitter.com/user/status/123/photo/1",
        ),
        (
            "https://www.instagram.com/reel/Cabc123/?igsh=xyz",
            "https://kkinstagram.com/reel/Cabc123/",
        ),
        ("https://instagram.com/p/Cabc123/", "https://kkinstagram.com/p/Cabc123/"),
        ("https://www.tiktok.com/@u/video/7123?_r=1&_t=x", "https://tnktok.com/@u/video/7123"),
        ("https://vm.tiktok.com/ZMabc/", "https://vm.tnktok.com/ZMabc/"),
        (
            "https://bsky.app/profile/a.bsky.social/post/3kabc",
            "https://bskx.app/profile/a.bsky.social/post/3kabc",
        ),
        # tracking removal, keeping meaningful params
        ("https://youtu.be/dQw4w9WgXcQ?si=abc123", "https://youtu.be/dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ?si=abc&t=42", "https://youtu.be/dQw4w9WgXcQ?t=42"),
        (
            "https://www.youtube.com/watch?v=abc&list=PL1&si=x&feature=shared",
            "https://www.youtube.com/watch?v=abc&list=PL1",
        ),
        (
            "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC?si=abcd",
            "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC",
        ),
        ("https://example.com/a?utm_source=x&utm_medium=y&id=5", "https://example.com/a?id=5"),
        ("https://example.com/a?fbclid=IwAR", "https://example.com/a"),
        (
            "https://www.reddit.com/r/x/comments/1/t/?share_id=abc&utm_name=iossmf",
            "https://www.reddit.com/r/x/comments/1/t/",
        ),
        (
            "https://www.amazon.com/Some-Thing/dp/B000123456/ref=sr_1_1?keywords=x",
            "https://www.amazon.com/dp/B000123456",
        ),
        ("https://www.threads.net/@u/post/abc?xmt=AQG", "https://www.threads.net/@u/post/abc"),
        # "*" sites keep the query of pages that need it, minus global trackers
        ("https://x.com/search?q=leafs&utm_source=x", "https://x.com/search?q=leafs"),
        (
            "https://www.amazon.com/s?k=hockey+stick&utm_medium=y",
            "https://www.amazon.com/s?k=hockey+stick",
        ),
        ("https://www.tiktok.com/search?q=goal&ttclid=1", "https://www.tiktok.com/search?q=goal"),
        # non-content pages of "*" sites still lose that site's own trackers
        ("https://x.com/someuser?s=21&t=abc", "https://x.com/someuser"),
        ("https://x.com/search?q=leafs&s=21", "https://x.com/search?q=leafs"),
        ("https://www.tiktok.com/@someuser?_t=8abc&_r=1", "https://www.tiktok.com/@someuser"),
        (
            "https://www.amazon.com/stores/page/ABC?ref_=ast_bln&tag=aff-20",
            "https://www.amazon.com/stores/page/ABC",
        ),
        ("https://www.amazon.com/s?k=puck&crid=X&ref=nb", "https://www.amazon.com/s?k=puck"),
        ("https://vm.tiktok.com/ZMabc/?_r=1", "https://vm.tnktok.com/ZMabc/"),
        (
            "https://www.aliexpress.com/item/100.html?spm=a&gps-id=b",
            "https://www.aliexpress.com/item/100.html",
        ),
    ],
)
def test_clean_url(url, expected):
    assert clean_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/user",  # profile, not a status: no proxy
        "https://instagram.com/someone/",
        "https://example.com/search?q=si",
        "https://example.com/page?si=keep",  # si only stripped on known sites
        "https://www.youtube.com/watch?v=abc&t=10",
        "https://en.wikipedia.org/wiki/Foo_(bar)",
        "https://x.com/search?q=leafs",
        "https://www.amazon.com/s?k=hockey",
        "https://www.aliexpress.com/w/wholesale-hockey.html?SearchText=hockey",
    ],
)
def test_clean_url_untouched(url):
    assert clean_url(url) == url


def test_find_links_skips_code_and_suppressed():
    msg = "`https://x.com/a/status/1` <https://x.com/b/status/2> ```https://x.com/c/status/3```"
    assert find_links(msg) == []


def test_find_links_trailing_punctuation_and_dedupe():
    msg = "look https://x.com/a/status/1, again https://x.com/a/status/1."
    links = find_links(msg)
    assert [link.original for link in links] == ["https://x.com/a/status/1"]
    assert links[0].proxied


def test_find_links_spoiler():
    links = find_links("||https://x.com/a/status/1||")
    assert links[0].spoiler and links[0].fixed == "https://fxtwitter.com/a/status/1"


def test_tracking_only_is_not_proxied():
    (link,) = find_links("https://youtu.be/abc?si=x")
    assert not link.proxied


def test_rewrite_content():
    msg = "hi https://x.com/a/status/1 and https://youtu.be/v?si=1 ok"
    assert (
        rewrite_content(msg, find_links(msg))
        == "hi https://fxtwitter.com/a/status/1 and https://youtu.be/v ok"
    )


def test_no_links():
    assert find_links("just text") == []


def test_twitter_proxy_override():
    o = twitter_overrides("vxtwitter.com")
    assert clean_url("https://x.com/u/status/1", o) == "https://vxtwitter.com/u/status/1"
    assert clean_url("https://instagram.com/p/abc/", o) == "https://kkinstagram.com/p/abc/"
    assert (
        find_links("https://twitter.com/u/status/1", o)[0].fixed
        == "https://vxtwitter.com/u/status/1"
    )


def test_reply_text_spoilers():
    links = find_links("https://x.com/a/status/1 ||https://x.com/b/status/2||")
    assert (
        reply_text(links)
        == "https://fxtwitter.com/a/status/1\n||https://fxtwitter.com/b/status/2||"
    )


def test_reply_text_stops_at_the_limit():
    links = find_links("https://x.com/a/status/1 https://x.com/b/status/2")
    assert reply_text(links, limit=40) == "https://fxtwitter.com/a/status/1"


def test_twitter_overrides():
    o = twitter_overrides("fixupx.com")
    assert clean_url("https://twitter.com/u/status/1", o) == "https://fixupx.com/u/status/1"


def test_rewrite_leaves_code_and_suppressed_copies_alone():
    msg = "https://x.com/a/status/1 `https://x.com/a/status/1` <https://x.com/a/status/1>"
    assert rewrite_content(msg, find_links(msg)) == (
        "https://fxtwitter.com/a/status/1 `https://x.com/a/status/1` <https://x.com/a/status/1>"
    )


def test_rewrite_does_not_touch_longer_urls_sharing_a_prefix():
    # the second URL starts with the first but is a different (suppressed) link
    msg = "https://x.com/a/status/1 <https://x.com/a/status/12> https://x.com/a/status/1."
    assert rewrite_content(msg, find_links(msg)) == (
        "https://fxtwitter.com/a/status/1 <https://x.com/a/status/12> "
        "https://fxtwitter.com/a/status/1."
    )


def test_rewrite_keeps_spoilers_and_masked_links():
    msg = "||https://x.com/a/status/1|| [tweet](https://x.com/b/status/2)"
    assert rewrite_content(msg, find_links(msg)) == (
        "||https://fxtwitter.com/a/status/1|| [tweet](https://fxtwitter.com/b/status/2)"
    )
