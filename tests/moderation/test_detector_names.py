"""Detector names are written out as strings in several maps: a typo there
silently disables its entry (an edit no longer re-checked, a DM without its
reason), so every name must be one a detector carries."""

import pytest

from vezina.cogs.moderation import buttons, link_checks
from vezina.config import ModerationConfig
from vezina.moderation.detectors import CONTENT_DETECTORS, build_detectors
from vezina.moderation.linkbans import BannedLinkDetector
from vezina.moderation.notice import LINK_DETECTORS, WARNINGS, WHY, warning_notice
from vezina.moderation.reports import STATUS_BY_ACTION, WORD_DETECTORS
from vezina.moderation.unmask import MAX_URLS
from vezina.moderation.wordlists import Wordlists

NO_WORDS = Wordlists(severe=frozenset(), report=frozenset(), phishing_domains=frozenset())
DETECTOR_NAMES = {d.name for d in build_detectors(ModerationConfig(), NO_WORDS)} | {
    BannedLinkDetector.name,  # added per message, on the bot's banned links
    link_checks.MALICIOUS_LINK,  # the cog's own verdicts
    link_checks.LINK_FLOOD,
    link_checks.UNCHECKED_LINKS,
}


@pytest.mark.parametrize(
    "names",
    [CONTENT_DETECTORS, WHY, LINK_DETECTORS, WARNINGS, WORD_DETECTORS],
    ids=["CONTENT_DETECTORS", "WHY", "LINK_DETECTORS", "WARNINGS", "WORD_DETECTORS"],
)
def test_every_detector_named_in_a_map_exists(names):
    assert set(names) <= DETECTOR_NAMES


def test_every_report_button_has_a_status():
    assert set(STATUS_BY_ACTION) == set(buttons.BUTTONS)


def test_too_many_links_warning_names_the_cap():
    text = warning_notice("Srv", "#general", ["too_many_links"])
    assert f"more links than can be checked (over {MAX_URLS}," in text
