from datetime import UTC, datetime, timedelta

import pytest

from vezina.config import ModerationConfig
from vezina.moderation.detectors import (
    MessageInfo,
    Severity,
    UserHistory,
    build_detectors,
    evaluate,
    evaluate_edit,
)
from vezina.moderation.security import (
    ArchiveAttachmentDetector,
    ChannelHopDetector,
    DangerousLinkDetector,
    DisguisedFileDetector,
    TooManyLinksDetector,
    extract_urls,
    link_file_name,
)
from vezina.moderation.unmask import MAX_URLS, too_many_urls
from vezina.moderation.wordlists import Wordlists

T0 = datetime(2026, 11, 1, 20, 0, tzinfo=UTC)
_ids = iter(range(1, 10_000))
WORDS = Wordlists(severe=frozenset(), report=frozenset(), phishing_domains=frozenset())


def msg(content="hello", *, channel=10, seconds=0.0, files=(), kinds=(), author=1, game=False):
    return MessageInfo(
        in_game_channel=game,
        message_id=next(_ids),
        author_id=author,
        channel_id=channel,
        content=content,
        attachment_filenames=tuple(files),
        created_at=T0 + timedelta(seconds=seconds),
        account_created_at=T0 - timedelta(days=365),
        attachment_kinds=tuple(kinds),
    )


@pytest.fixture
def history():
    return UserHistory()


# --- channel hop ---


def test_channel_hop_quarantines_and_names_every_message(history):
    hop = ChannelHopDetector(messages=3, channels=3, window_seconds=10)
    sent = [msg("hi", channel=c, seconds=i * 2) for i, c in enumerate((1, 2, 3))]
    results = []
    for m in sent:
        history.add(m)
        results.append(hop.check(m, history))
    assert results[:2] == [None, None]
    verdict = results[2]
    assert verdict is not None and verdict.severity is Severity.SECURITY
    assert verdict.message_ids == tuple(m.message_id for m in sent)
    assert "3 channels" in verdict.reason


def test_channel_hop_ignores_game_channels_when_asked(history):
    hop = ChannelHopDetector(messages=3, channels=3, window_seconds=10, ignore_game_channels=True)
    goal = [msg("GOAL", channel=1, game=True), msg("GOAL", channel=2), msg("GOAL", channel=3)]
    for m in goal:
        history.add(m)
        assert hop.check(m, history) is None  # a goal: game channel, #general, team
    spray = msg("free nitro", channel=4, seconds=1)
    history.add(spray)
    verdict = hop.check(spray, history)
    assert verdict is not None and "3 messages in 3 channels" in verdict.reason
    # the game-channel message is deleted with the rest
    assert verdict.message_ids == tuple(m.message_id for m in [*goal, spray])


def test_channel_hop_counts_game_channels_by_default(history):
    hop = ChannelHopDetector(messages=3, channels=3, window_seconds=10)
    sent = [msg(channel=1, game=True), msg(channel=2), msg(channel=3)]
    for m in sent:
        history.add(m)
    assert hop.check(sent[-1], history) is not None


def test_build_detectors_ignores_game_channels_by_default(history):
    hops = [d for d in build_detectors(ModerationConfig(), WORDS) if d.name == "channel_hop"]
    assert isinstance(hops[0], ChannelHopDetector) and hops[0].ignore_game_channels
    strict = build_detectors(ModerationConfig(hop_ignore_game_channels=False), WORDS)
    assert not next(d for d in strict if isinstance(d, ChannelHopDetector)).ignore_game_channels


def test_channel_hop_needs_enough_channels_and_speed(history):
    hop = ChannelHopDetector(messages=3, channels=3, window_seconds=10)
    for m in [msg(channel=1), msg(channel=2), msg(channel=2, seconds=1), msg(channel=1, seconds=2)]:
        history.add(m)
        assert hop.check(m, history) is None
    slow = UserHistory()
    for i, c in enumerate((1, 2, 3)):
        m = msg(channel=c, seconds=i * 6)
        slow.add(m)
        assert hop.check(m, slow) is None
    other = msg(channel=3, author=2, seconds=3)  # someone else in a third channel
    history.add(other)
    assert hop.check(other, history) is None


# --- attachments ---


@pytest.mark.parametrize("name", ["stuff.zip", "a.tar.gz", "x.7Z", "pack.rar.", "b.cab"])
def test_archive_attachment(history, name):
    verdict = ArchiveAttachmentDetector().check(msg(files=["cat.png", name]), history)
    assert verdict is not None and verdict.severity is Severity.SECURITY


@pytest.mark.parametrize("name", ["cat.png", "zip", "report.docx", "a.zip.png", "disk.iso"])
def test_not_archive_attachment(history, name):
    assert ArchiveAttachmentDetector().check(msg(files=[name]), history) is None


def test_disguised_file(history):
    m = msg(files=["ok.png", "cat.png"], kinds=["", "pe"])
    verdict = DisguisedFileDetector().check(m, history)
    assert verdict is not None and verdict.severity is Severity.SECURITY
    assert "cat.png" in verdict.reason and "program" in verdict.reason
    fine = msg(files=["cat.png", "r.docx", "x.exe"], kinds=["", "zip_document", "pe"])
    assert DisguisedFileDetector().check(fine, history) is None
    unsniffed = msg(files=["cat.png"])  # attachment_kinds empty: nothing known
    assert DisguisedFileDetector().check(unsniffed, history) is None


# --- links ---


def test_extract_urls_is_unmasks():
    # one extractor for every link check: backslashes are slashes, as a browser reads them
    text = (
        "see <https://a.example/x.zip>, [here](https://b.example/y?q=1) and "
        "www.c.example/z. also discord.gg/abc! not e.g. this https://d.example\\e.exe"
    )
    assert extract_urls(text) == [
        "https://a.example/x.zip",
        "https://b.example/y?q=1",
        "https://www.c.example/z",
        "https://discord.gg/abc",
        "https://d.example/e.exe",
    ]


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://a.example/dl/setup.exe?token=1#x", "setup.exe"),
        ("https://a.example/dl/setup%2Eexe", "setup.exe"),
        ("https://a.example/dl/setup%252Eexe", "setup.exe"),
        ("https://a.example/file.zip/", ""),
        ("https://nhl.com", ""),
        ("https://web.archive.org/web/2020/https://nhl.com", ""),
        ("https://web.archive.org/web/2020/https://x.example/a.exe", "a.exe"),
        ("evil.example/payload.scr", "payload.scr"),
    ],
)
def test_link_file_name(url, name):
    assert link_file_name(url) == name


@pytest.mark.parametrize(
    "text",
    [
        "grab https://cdn.example/free/nitro.exe",
        "https://x.example/a/b/stream.ZIP?dl=1",
        "<https://x.example/tool%2Ebat>",
        "[click](https://x.example/game.apk)",
        "https://x.example\\setup.exe",  # a browser reads "\\" as "/"
        "https://x.example/dl\\tool%2Escr",
    ],
)
def test_dangerous_link(history, text):
    verdict = DangerousLinkDetector().check(msg(text), history)
    assert verdict is not None and verdict.severity is Severity.SECURITY
    assert "x.example" not in verdict.reason and "cdn.example" not in verdict.reason


@pytest.mark.parametrize(
    ("text", "how"),
    [
        ("x.example/setup.msi", "named, not a clickable link"),  # Discord doesn't link it
        ("is `https://x.example/setup.exe` safe?", "quoted: in code or defanged"),
        ("hxxps://x.example/payload.zip", "quoted: in code or defanged"),
        ("```\nhttps://x.example/a.scr\n```", "quoted: in code or defanged"),
    ],
)
def test_quoted_or_named_dangerous_link_is_high(history, text, how):
    verdict = DangerousLinkDetector().check(msg(text), history)
    assert verdict is not None and verdict.severity is Severity.HIGH, text
    assert f"file ({how}): `" in verdict.reason, verdict.reason
    assert "x.example" not in verdict.reason


def test_clickable_dangerous_link_beside_a_quoted_one_is_security(history):
    text = "`https://x.example/a.exe` and https://y.example/b.exe"
    verdict = DangerousLinkDetector().check(msg(text), history)
    assert verdict is not None and verdict.severity is Severity.SECURITY
    assert "y[.]example/b[.]exe" in verdict.reason


def test_a_backtick_in_a_dangerous_link_stays_inside_its_code_span(history):
    verdict = DangerousLinkDetector().check(msg("https://x.example/a`b/setup.exe"), history)
    assert verdict is not None
    assert verdict.reason == "link to a .exe file: `https://x[.]example/ab/setup[.]exe`"


@pytest.mark.parametrize(
    "text",
    [
        "https://www.nhl.com/news/story",
        "https://setup.exe.com/",  # the host is not a file
        "https://zip.example",
        "https://github.com/chartjs/Chart.js",
        "https://web.archive.org/web/2020/https://nhl.com",
        "https://example.com/page.html?file=x.exe",
        "file.exe mentioned without a link",
    ],
)
def test_safe_links(history, text):
    assert DangerousLinkDetector().check(msg(text), history) is None


# --- wiring ---


def test_security_detectors_are_built_from_config(history):
    config = ModerationConfig(hop_messages=2, hop_channels=2, hop_window_seconds=5)
    detectors = build_detectors(config, WORDS)
    hop = next(d for d in detectors if d.name == "channel_hop")
    assert isinstance(hop, ChannelHopDetector)
    assert (hop.messages, hop.channels, hop.window_seconds) == (2, 2, 5)
    evaluate(detectors, msg(channel=1), history)
    verdicts = evaluate(detectors, msg(channel=2, seconds=1), history)
    assert verdicts[0].severity is Severity.SECURITY and verdicts[0].detector == "channel_hop"


def test_edits_rerun_link_but_not_hop_detectors():
    detectors = build_detectors(ModerationConfig(), WORDS)
    verdicts = evaluate_edit(detectors, msg("https://x.example/a.exe"))
    assert [v.detector for v in verdicts] == ["dangerous_link"]


@pytest.mark.parametrize(
    "text",
    [
        "https://x.example/setup.exe\\?q=1",  # read with the escape dropped: setup.exe
        "https://x.example/a\\b/setup.exe",  # a browser reads "\" as "/"
        "https://x.example/setup.exe\ufeff",  # U+FEFF: whitespace to Discord's client
    ],
)
def test_dangerous_link_read_in_every_way_a_client_may_open_it(history, text):
    verdict = DangerousLinkDetector().check(msg(text), history)
    assert verdict is not None and verdict.severity is Severity.SECURITY, text


# --- too_many_links: decoys can't push a link past the caps unchecked ---

DECOYS = " ".join(f"x.com/{i}" for i in range(MAX_URLS))  # bare, skip-listed, 1.9k chars
NESTED_DECOYS = "&".join(f"{c}=https://x.com/{i}" for i, c in enumerate("abcde", 1))


@pytest.mark.parametrize(
    "text",
    [
        f"{DECOYS} https://evil.example/login",
        f"{DECOYS} https://evil.example/setup.exe",
        f"https://www.google.com/url?{NESTED_DECOYS}&q=https://evil.example/login",
    ],
)
def test_decoy_floods_are_deleted(history, text):
    verdict = TooManyLinksDetector().check(msg(text), history)
    assert verdict is not None and verdict.severity is Severity.WARN, text
    assert verdict.detector == "too_many_links"


def test_decoys_hide_the_link_from_the_link_detectors_so_the_flood_counts(history):
    """Why the detector exists: past the cap the other link detectors see nothing."""
    text = f"{DECOYS} https://evil.example/setup.exe"
    assert all("evil" not in u for u in extract_urls(text))
    assert DangerousLinkDetector().check(msg(text), history) is None
    verdicts = evaluate(build_detectors(ModerationConfig(), WORDS), msg(text), history)
    assert [v.detector for v in verdicts] == ["too_many_links"]


@pytest.mark.parametrize(
    "text",
    [
        " ".join(f"x.com/{i}" for i in range(MAX_URLS - 1)) + " https://evil.example/login",
        "https://www.google.com/url?q=https://nhl.com/x and https://nhl.com",
        "https://r.example/?a=https://x.com/1&b=https://x.com/2&c=https://x.com/3",
        "no links here",
    ],
)
def test_ordinary_messages_are_not_floods(history, text):
    assert TooManyLinksDetector().check(msg(text), history) is None


def test_escaped_decoys_fill_the_clickable_reading_so_the_flood_counts(history):
    """`clickable_text` reads an escaped link both ways: 100 decoys are 200
    links there, enough to push a program link past the cap."""
    text = " ".join(f"https://x.co/\\_{i}" for i in range(100))
    text += " https://evil.example/setup.exe\\?q=1"
    assert not too_many_urls(text)
    verdict = TooManyLinksDetector().check(msg(text), history)
    assert verdict is not None and verdict.severity is Severity.WARN


def test_edits_rerun_the_flood_check():
    detectors = build_detectors(ModerationConfig(), WORDS)
    verdicts = evaluate_edit(detectors, msg(f"{DECOYS} https://evil.example/login"))
    assert [v.detector for v in verdicts] == ["too_many_links"]
