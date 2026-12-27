from datetime import UTC, datetime, timedelta

import pytest

from tests.data import shipped_wordlists
from vezina.config import ModerationConfig
from vezina.moderation.detectors import (
    CrossChannelBurstDetector,
    ExcessCussingDetector,
    ExecutableAttachmentDetector,
    MessageInfo,
    NewAccountLinkDetector,
    PG13WordDetector,
    PhishingDomainDetector,
    ReportWordDetector,
    SevereWordDetector,
    Severity,
    SpamRateDetector,
    UserHistory,
    Verdict,
    build_detectors,
    domain_matches,
    evaluate,
    evaluate_edit,
    extract_hostnames,
    has_link,
)
from vezina.moderation.wordlists import Wordlists

T0 = datetime(2026, 11, 1, 20, 0, tzinfo=UTC)
OLD_ACCOUNT = T0 - timedelta(days=365)
_ids = iter(range(1, 10_000))


def msg(content="hello", *, author=1, channel=10, seconds=0.0, files=(), account=OLD_ACCOUNT):
    return MessageInfo(
        message_id=next(_ids),
        author_id=author,
        channel_id=channel,
        content=content,
        attachment_filenames=tuple(files),
        created_at=T0 + timedelta(seconds=seconds),
        account_created_at=account,
    )


@pytest.fixture
def history():
    return UserHistory()


@pytest.fixture(scope="module")
def lists():
    return shipped_wordlists()


# --- history ---


def test_history_recent_filters_by_window_and_author(history):
    a, b, other = msg(seconds=0), msg(seconds=20), msg(author=2, seconds=20)
    for m in (a, b, other):
        history.add(m)
    assert history.recent(1, 10, T0 + timedelta(seconds=25)) == [b]
    assert history.recent(1, 60, T0 + timedelta(seconds=25)) == [a, b]


def test_history_prunes_old_messages():
    history = UserHistory(max_age_seconds=60)
    old = msg(seconds=0)
    history.add(old)
    new = msg(seconds=120)
    history.add(new)
    assert history.recent(1, 1000, new.created_at) == [new]
    history.prune(T0 + timedelta(seconds=500))
    assert history.recent(1, 1000, T0 + timedelta(seconds=500)) == []


def test_history_caps_per_user():
    history = UserHistory(per_user=3)
    for i in range(5):
        history.add(msg(seconds=i))
    assert len(history.recent(1, 100, T0 + timedelta(seconds=10))) == 3


# --- word detectors ---


def test_severe_word_detector(lists, history):
    v = SevereWordDetector(lists.severe).check(msg("f4gg0t"), history)
    assert v is not None
    assert v.severity is Severity.HIGH and v.detector == "severe_word"
    assert SevereWordDetector(lists.severe).check(msg("nice goal"), history) is None


def test_soft_variant_is_warn_not_high(lists, history):
    m = msg("nigga please")
    assert SevereWordDetector(lists.severe).check(m, history) is None
    v = PG13WordDetector(lists.pg13).check(m, history)
    assert v is not None and v.severity is Severity.WARN


def test_pg13_word_detector(lists, history):
    m = msg("you absolute c u n t")
    v = PG13WordDetector(lists.pg13).check(m, history)
    assert v == Verdict(Severity.WARN, "beyond PG-13: 'cunt'", "pg13_word", (m.message_id,))
    assert PG13WordDetector(lists.pg13).check(msg("fuck, what a deke"), history) is None


def test_excess_cussing_counts_occurrences(history):
    detector = ExcessCussingDetector(frozenset({"shit", "damn", "fuck"}), threshold=4)
    assert detector.check(msg("shit damn fuck"), history) is None
    m = msg("shit shit damn fuck!")
    v = detector.check(m, history)
    assert v == Verdict(Severity.WARN, "4 swear words", "excess_cussing", (m.message_id,))


def test_excess_cussing_off_below_one(history):
    assert ExcessCussingDetector(frozenset({"shit"}), threshold=0).check(msg("hi"), history) is None


def test_custom_removals_reach_every_list(history):
    words = Wordlists(
        severe=frozenset({"badword"}),
        report=frozenset({"meh"}),
        phishing_domains=frozenset(),
        slurs=frozenset({"slurword"}),
        profanity=frozenset({"darn"}),
        custom_add=frozenset({"newword"}),
        custom_remove=frozenset({"badword", "meh", "slurword", "darn"}),
    )
    detectors = build_detectors(ModerationConfig(excess_cussing=1), words)
    assert evaluate_edit(detectors, msg("badword meh slurword darn")) == []
    assert [v.detector for v in evaluate_edit(detectors, msg("newword"))] == ["pg13_word"]


def test_word_detectors_recheck_edits(lists):
    detectors = build_detectors(ModerationConfig(excess_cussing=2), lists)
    found = {v.detector for v in evaluate_edit(detectors, msg("shit, you cunt, shit"))}
    assert found == {"pg13_word", "excess_cussing"}


def test_report_word_detector(lists, history):
    m = msg("just kys")
    v = ReportWordDetector(lists.report).check(m, history)
    assert v == Verdict(Severity.LOW, "report-list term: 'kys'", "report_word", (m.message_id,))
    assert ReportWordDetector(lists.report).check(msg("great skills"), history) is None


# --- cross-channel burst ---


def _burst(history, contents_and_channels, detector):
    verdicts = []
    for i, (content, channel) in enumerate(contents_and_channels):
        m = msg(content, channel=channel, seconds=i * 2)
        history.add(m)
        verdicts.append((m, detector.check(m, history)))
    return verdicts


def test_burst_returns_all_message_ids(history):
    detector = CrossChannelBurstDetector(channels=4, window_seconds=30)
    posts = [(f"FREE NITRO here{'!' * i}", ch) for i, ch in enumerate((1, 2, 3, 4))]
    results = _burst(history, posts, detector)
    assert all(v is None for _, v in results[:3])
    last = results[-1][1]
    assert last.severity is Severity.HIGH
    assert last.message_ids == tuple(sorted(m.message_id for m, _ in results))


def test_burst_tolerates_small_differences(history):
    detector = CrossChannelBurstDetector(channels=3, window_seconds=30)
    posts = [
        ("check out my stream at twitch tv xyz", 1),
        ("check out my stream at twitch tv xyz1", 2),
    ]
    posts.append(("Check out my stream at twitch.tv/xyz", 3))
    assert _burst(history, posts, detector)[-1][1] is not None


def test_burst_ignores_single_channel_repeats(history):
    detector = CrossChannelBurstDetector(channels=4, window_seconds=30)
    results = _burst(history, [("goal!", 1)] * 6, detector)
    assert all(v is None for _, v in results)


def test_burst_ignores_different_messages_and_old_ones(history):
    detector = CrossChannelBurstDetector(channels=2, window_seconds=30)
    assert (
        _burst(history, [("go leafs", 1), ("what a save by the goalie", 2)], detector)[-1][1]
        is None
    )
    history.add(msg("spam", channel=1, seconds=0))
    late = msg("spam", channel=2, seconds=100)
    history.add(late)
    assert detector.check(late, history) is None


# --- attachments ---


@pytest.mark.parametrize(
    "name", ["setup.exe", "Game.JAR", "photo.png.exe", "invoice.pdf.scr", "run.bat.", "x.lnk"]
)
def test_executable_attachment(history, name):
    v = ExecutableAttachmentDetector().check(msg(files=["ok.png", name]), history)
    assert v is not None
    assert v.severity is Severity.SECURITY and name in v.reason


def test_double_extension_marked_disguised(history):
    v = ExecutableAttachmentDetector().check(msg(files=["photo.png.exe"]), history)
    assert v is not None
    assert "disguised" in v.reason


@pytest.mark.parametrize("name", ["photo.png", "clip.mp4", "exe", "notes.exe.txt", "README"])
def test_safe_attachments(history, name):
    assert ExecutableAttachmentDetector().check(msg(files=[name]), history) is None


# --- phishing ---


def test_extract_hostnames():
    text = "see [steam](https://Login.Example.com:443/a?b) or bare evil.ru, and <http://u@x.io>"
    assert extract_hostnames(text) == {"login.example.com", "evil.ru", "x.io"}


def test_domain_matches_exact_and_subdomain():
    domains = frozenset({"dlscord.gift"})
    assert domain_matches("dlscord.gift", domains) == "dlscord.gift"
    assert domain_matches("free.nitro.dlscord.gift", domains) == "dlscord.gift"
    assert domain_matches("notdlscord.gift", domains) is None
    assert domain_matches("gift", domains) is None


@pytest.mark.parametrize(
    "text",
    [
        "free nitro https://dlscord.gift/abc",
        "[discord.com](https://login.steamcommunlty.com/trade)",
        "https://redirect.example/?to=https://dlscord.gift/abc",  # a redirect's target
        "https://dlscord.gift/abc?hxxp",  # a marker in the query defangs nothing
    ],
)
def test_phishing_detector_hits(lists, history, text):
    v = PhishingDomainDetector(lists.phishing_domains).check(msg(text), history)
    assert v is not None
    assert v.severity is Severity.SECURITY  # quarantined until a moderator acts


@pytest.mark.parametrize(
    "text",
    [
        "is `https://dlscord.gift/abc` a scam?",
        "careful:\n```\nhttps://dlscord.gift/abc\n```",
        "don't click hxxps://dlscord.gift/abc",
    ],
)
def test_phishing_detector_quoted_link_is_high_not_security(lists, history, text):
    v = PhishingDomainDetector(lists.phishing_domains).check(msg(text), history)
    assert v is not None and v.severity is Severity.HIGH  # a warning: no quarantine
    assert "quoted" in v.reason


@pytest.mark.parametrize(
    "text", ["go to steamcommunlty.com now", "dlscord.gift/abc", "www.dlscord.gift"]
)
def test_phishing_detector_bare_domain_is_high_not_security(lists, history, text):
    v = PhishingDomainDetector(lists.phishing_domains).check(msg(text), history)
    assert v is not None and v.severity is Severity.HIGH  # Discord links no bare domain
    assert "named, not a clickable link" in v.reason


def test_phishing_detector_clickable_copy_beside_a_quoted_one_is_security(lists, history):
    text = "`https://dlscord.gift/abc` see https://dlscord.gift/abc"
    v = PhishingDomainDetector(lists.phishing_domains).check(msg(text), history)
    assert v is not None and v.severity is Severity.SECURITY


def test_phishing_detector_ignores_real_domains(lists, history):
    text = "https://discord.com/invite/x and https://steamcommunity.com/id/me"
    assert PhishingDomainDetector(lists.phishing_domains).check(msg(text), history) is None


# --- spam rate ---


def test_spam_rate_low_then_high(history):
    detector = SpamRateDetector(messages=5, window_seconds=10)
    verdicts = []
    ids = []
    for i in range(5):
        m = msg(f"m{i}", seconds=i)
        ids.append(m.message_id)
        history.add(m)
        verdicts.append(detector.check(m, history))
    assert verdicts[:2] == [None, None]
    assert verdicts[2].severity is Severity.LOW  # ceil(5 * 0.6) == 3
    assert verdicts[4].severity is Severity.HIGH
    assert verdicts[4].message_ids == tuple(ids)


def test_spam_rate_slow_messages_ok(history):
    detector = SpamRateDetector(messages=3, window_seconds=10)
    for i in range(6):
        m = msg(seconds=i * 20)
        history.add(m)
        assert detector.check(m, history) is None


# --- new account links ---


@pytest.mark.parametrize("text", ["https://x.com", "www.site.org", "join discord.gg/abc"])
def test_has_link(text):
    assert has_link(text)


@pytest.mark.parametrize("text", ["e.g. this", "file photo.png", "no links"])
def test_has_no_link(text):
    assert not has_link(text)


def test_new_account_link(history):
    detector = NewAccountLinkDetector(new_account_days=7)
    young = T0 - timedelta(days=2)
    v = detector.check(msg("https://x.com", account=young), history)
    assert v is not None
    assert v.severity is Severity.LOW
    assert detector.check(msg("no link", account=young), history) is None
    assert detector.check(msg("https://x.com"), history) is None


# --- evaluate ---


def test_build_detectors_uses_config(lists):
    config = ModerationConfig(burst_channels=2, spam_messages=10)
    detectors = build_detectors(config, lists)
    names = {d.name for d in detectors}
    assert names == {
        "channel_hop",
        "archive_attachment",
        "disguised_file",
        "dangerous_link",
        "too_many_links",
        "severe_word",
        "report_word",
        "pg13_word",
        "excess_cussing",
        "cross_channel_burst",
        "executable_attachment",
        "phishing_domain",
        "discord_lookalike",
        "spam_rate",
        "new_account_link",
        "piracy_link",
        "vertical_spam",
    }
    burst = next(d for d in detectors if d.name == "cross_channel_burst")
    assert isinstance(burst, CrossChannelBurstDetector) and burst.channels == 2


def test_evaluate_records_history_and_sorts_high_first(lists, history):
    detectors = build_detectors(ModerationConfig(), lists)
    young = T0 - timedelta(days=1)
    m = msg("kys https://dlscord.gift/x", account=young)
    verdicts = evaluate(detectors, m, history)
    severities = [Severity.SECURITY, Severity.SECURITY, Severity.LOW, Severity.LOW]
    assert [v.severity for v in verdicts] == severities
    assert [v.detector for v in verdicts[:2]] == ["phishing_domain", "discord_lookalike"]
    assert history.recent(m.author_id, 1, m.created_at) == [m]


def test_evaluate_clean_message(lists, history):
    assert evaluate(build_detectors(ModerationConfig(), lists), msg("go habs go"), history) == []


@pytest.mark.parametrize("text", ["a." * 2000, ".a" * 2000, "a-" * 2000, ("a." * 300 + "/") * 6])
def test_link_scans_are_linear_on_adversarial_text(text):
    """A backtracking domain regex took ~0.4 s per 4000-char message like this."""
    import time

    start = time.perf_counter()
    extract_hostnames(text)
    has_link(text)
    assert time.perf_counter() - start < 0.05


def test_hostnames_edge_cases():
    assert extract_hostnames("-evil.com- and a..b.io x.1 y.c0m") == {"evil.com", "b.io", "y.c0m"}
    assert has_link("see -a.bb/b") and not has_link("-.b/a") and not has_link("a.b/")


@pytest.mark.parametrize("content", ["GOAL", "gg", "LETS GO", ""])
def test_burst_ignores_short_chatter_and_screenshots(history, content):
    detector = CrossChannelBurstDetector(channels=4, window_seconds=30)
    verdicts = []
    for i, ch in enumerate((1, 2, 3, 4, 5)):
        m = msg(content, channel=ch, seconds=i, files=("image.png",))
        history.add(m)
        verdicts.append(detector.check(m, history))
    assert verdicts == [None] * 5


def test_burst_still_catches_short_links_and_pings(history):
    detector = CrossChannelBurstDetector(channels=3, window_seconds=30)
    assert _burst(history, [("discord.gg/x", c) for c in (1, 2, 3)], detector)[-1][1]
    assert _burst(history, [("@everyone", c) for c in (4, 5, 6)], detector)[-1][1]


def test_burst_catches_long_copies_and_stays_fast_on_long_distinct_messages(history):
    """Comparing full 4000-char messages (and re-normalizing every history message
    each time) stalled the event loop for ~0.1 s per message."""
    import random
    import time

    detector = CrossChannelBurstDetector(channels=4, window_seconds=30)
    rng = random.Random(1)
    spam = "claim your free nitro now " * 150
    assert _burst(history, [(spam + str(c), c) for c in (1, 2, 3, 4)], detector)[-1][1]

    other = UserHistory()
    worst = 0.0
    for i in range(23):  # just under the spam-rate limit for a 30 s window
        text = " ".join(
            "".join(rng.choice("abcdefghij") for _ in range(rng.randint(2, 8))) for _ in range(600)
        )[:4000]
        m = msg(text, author=7, channel=i % 4, seconds=i * 1.3)
        other.add(m)
        start = time.perf_counter()
        assert detector.check(m, other) is None
        worst = max(worst, time.perf_counter() - start)
    assert worst < 0.05
