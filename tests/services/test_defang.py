import re
import time

import pytest

from vezina.services.defang import defang_for_code, defang_links, defang_url

ESCAPED_OR_CODE = re.compile(r"\\.|`[^`]*`")


def outside_code(text: str) -> str:
    """What Discord renders as plain text: code spans and escaped characters removed."""
    return ESCAPED_OR_CODE.sub(" ", text)


def assert_nothing_clickable(out: str) -> None:
    plain = outside_code(out)
    assert "://" not in plain  # Discord autolinks schemed URLs outside code spans
    assert "[" not in plain and "]" not in plain  # no masked link can form
    assert "<" not in plain  # no <url>, <@mention>, </command:id>
    assert re.search(r"\w\.\w", plain) is None  # no live host


def test_defang_url_replaces_every_dot_including_fullwidth():
    assert defang_url("https://a.b.c/d.exe") == "https://a[.]b[.]c/d[.]exe"
    assert defang_url("evil\u3002com\uff0enet\uff61org") == "evil[.]com[.]net[.]org"


def test_defang_for_code_drops_backticks_and_cuts():
    # a backtick in a link's path would end the code span it is shown in
    assert defang_for_code("https://evil.com/a`b.exe") == "https://evil[.]com/ab[.]exe"
    assert defang_for_code("https://e.com/" + "x" * 300) == ("https://e[.]com/" + "x" * 300)[:200]
    assert defang_for_code("https://e.com/" + "x" * 300, limit=None).endswith("x" * 300)


def test_schemed_url_in_a_code_span():
    assert defang_links("see https://a.b/c now") == "see `https://a[.]b/c` now"


def test_odd_schemes_and_angle_brackets():
    assert defang_links("hxxp://evil.com") == "`hxxp://evil[.]com`"
    assert defang_links("<https://evil.com>") == "\\<`https://evil[.]com`>"
    assert defang_links("https:/\\evil.com") == "`https:/\\evil[.]com`"


def test_masked_link_shows_label_and_url():
    out = defang_links("[Click to appeal](https://evil.com/x)")
    assert out == "Click to appeal (`https://evil[.]com/x`)"
    assert defang_links("[](<https://evil.com>)") == "`https://evil[.]com`"
    plain = defang_links("[Click](https://evil.com)", code=False)
    assert plain == "Click (https\\[:\\]//evil\\[.\\]com)"


def test_masked_link_url_in_the_label_is_defanged_too():
    out = defang_links("[https://good.com](https://evil.com)")
    assert out == "`https://good[.]com` (`https://evil[.]com`)"


def test_unparsed_masked_link_syntax_is_escaped():
    out = defang_links('[Click](https://evil.com/[x] "title")')
    assert_nothing_clickable(out)
    assert "\\[Click\\]" in out


def test_bare_domains():
    assert defang_links("go to evil.com/x.") == "go to `evil[.]com/x`."
    assert defang_links("(see www.evil.com)") == "(see `www[.]evil[.]com`)"
    assert defang_links("mail a@evil.com") == "mail a@`evil[.]com`"
    assert defang_links("evil\u3002com") == "`evil[.]com`"


def test_ordinary_text_is_left_alone():
    text = "e.g. a 3.5 GAA, v1.2.3 in the U.S. on 1.1.2026 :)"
    assert defang_links(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "https://evil%2Ecom/login",
        "https://evil\u3002com",
        "https://\u0435vil.com",  # Cyrillic e
        "htt\u200bps://evil.com",
        "HTTPS://EVIL.COM",
        "https://a.b/c?u=https://d.e",
        "[x](https://evil.com)[y](https://evil.com)",
        "[Click](<https://evil.com>)",
        "x[a](https://evil.com)",
        "https://xn--e1afmkfd.xn--p1ai/",
        "`` https://evil.com ``",
        "a ` https://evil.com ` b",
    ],
)
@pytest.mark.parametrize("code", [True, False])
def test_tricks_never_end_up_clickable(text, code):
    assert_nothing_clickable(defang_links(text, code=code))


def test_plain_mode_breaks_the_scheme_and_escapes_brackets():
    assert defang_links("https://a.b/c", code=False) == "https\\[:\\]//a\\[.\\]b/c"
    assert defang_links("https://evil%2Ecom", code=False) == "https\\[:\\]//evil%2Ecom"
    assert "`" not in defang_links("see evil.com", code=False)


def test_backticks_cannot_break_out_of_a_code_span():
    out = defang_links("x ` https://evil.com/`a`.b|| ``")
    assert out == "x \\` `https://evil[.]com/%60a%60[.]b`\\|\\| \\`\\`"
    # every unescaped backtick is one of ours, in pairs around each link
    assert re.sub(r"\\.", "", out).count("`") == 2


def test_pipes_cannot_close_a_surrounding_spoiler():
    out = defang_links("a|| https://e.vil/||x")
    assert "||" not in re.sub(r"\\.", "", out).replace("%7C", "")


def test_mentions_are_neutralised():
    out = defang_links("@everyone @here <@123> <@&4> </ban:5> <t:1>")
    assert "@everyone" not in out and "@here" not in out
    assert out.count("\\<") == 4


def test_backslash_cannot_cancel_an_escape():
    assert defang_links("a\\[b](https://x.y)") == "a\\\\b (`https://x[.]y`)"
    assert defang_links("a\\|\\`") == "a\\\\\\|\\\\\\`"


@pytest.mark.parametrize(
    "hostile",
    [
        "[](" + "x" * 100_000,
        "[](x" * 30_000,
        "[" * 100_000,
        "a1." * 40_000,
        "a" * 100_000,
        "https:" * 20_000,
        "[a](b" * 30_000,
        ")" * 100_000 + "a.com",
        "`|" * 50_000,
        "a." * 50_000 + "1",
    ],
)
def test_long_hostile_input_is_fast(hostile):
    start = time.perf_counter()
    defang_links(hostile)
    defang_links(hostile, code=False)
    assert time.perf_counter() - start < 2


def test_every_dot_a_browser_reads_in_a_host_is_defanged():
    for dot in ("\u3002", "\uff0e", "\uff61", "\ufe52", "\u2024"):
        assert defang_url(f"https://evil{dot}com/") == "https://evil[.]com/"
        assert "evil[.]com" in defang_links(f"see evil{dot}com/x")
