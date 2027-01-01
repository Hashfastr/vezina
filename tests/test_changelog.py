from importlib import resources

from vezina import changelog
from vezina.changelog import (
    EMBEDS_PER_MESSAGE,
    MESSAGE_CHARS_MAX,
    Page,
    Section,
    batches,
    parse,
    render,
    section_pages,
    split_text,
)
from vezina.services.text import EMBED_DESCRIPTION_MAX

TEXT = """<!-- notes for editors: ## 9.9 is not a section -->
<!-- baseline: 1.0 -->

# Change log

## 1.2 (date to be decided)
### New for everyone
- Two
### Announcement
**Hello**
- Short two
### Behind the scenes
- Quiet

## 1.1
- One

## 1.0
The start.

## 0.9
- Old
"""


def test_parse_sections_newest_first_and_the_baseline_marker():
    log = parse(TEXT)
    assert log.versions() == ["1.2", "1.1", "1.0", "0.9"]
    assert log.baseline == "1.0"
    newest = log.sections[0]
    assert newest.heading == "1.2 (date to be decided)"
    assert newest.notes == "### New for everyone\n- Two\n### Behind the scenes\n- Quiet"
    assert newest.announcement == "**Hello**\n- Short two"
    assert log.sections[2].notes == "The start." and log.sections[2].announcement == ""


def test_since_baseline_stops_at_the_baseline():
    log = parse(TEXT)
    assert [s.version for s in log.since_baseline()] == ["1.2", "1.1"]
    unmarked = parse(TEXT.replace("<!-- baseline: 1.0 -->", ""))
    assert unmarked.baseline is None
    assert len(unmarked.since_baseline()) == 4
    assert parse("<!-- baseline: 1.1 -->\n## 1.1\n- x").since_baseline() == ()


def test_find_accepts_a_tag_name():
    log = parse(TEXT)
    found = log.find("v1.1")
    assert found is not None and found.version == "1.1"
    assert log.find(" 1.2 ") is log.sections[0]
    assert log.find("2.0") is None


def test_render_turns_subheadings_bold():
    assert render("### For moderators\n- `/links`") == "**For moderators**\n- `/links`"


def test_split_text_cuts_between_lines_within_the_limit():
    lines = [f"- line {i:03} " + "x" * 80 for i in range(200)]
    chunks = split_text("\n".join(lines))
    assert len(chunks) > 1
    assert all(len(c) <= EMBED_DESCRIPTION_MAX for c in chunks)
    assert "\n".join(chunks).splitlines() == lines


def test_split_text_cuts_a_line_longer_than_the_limit():
    chunks = split_text("short\n" + "y" * 10 + "\nend", limit=4)
    assert chunks == ["shor", "t", "yyyy", "yyyy", "yy", "end"]
    assert split_text("  \n\n") == []


def test_section_pages_continue_and_fall_back():
    long_notes = "\n".join("- " + "z" * 100 for _ in range(100))
    pages = section_pages(Section("1.1", "1.1 (rc)", long_notes, ""))
    assert pages[0].title == "Vezina 1.1 (rc)"
    assert all(p.title == "Vezina 1.1 (rc) (continued)" for p in pages[1:])
    assert all(len(p.description) <= EMBED_DESCRIPTION_MAX for p in pages)
    (empty,) = section_pages(Section("1.0", "1.0", "", ""), announcement=True)
    assert empty.title == "Vezina 1.0: announcement for members"
    assert empty.description == "(nothing listed)"


def test_batches_respect_the_message_limits():
    small = [Page("t", "d" * 10) for _ in range(23)]
    assert [len(b) for b in batches(small)] == [10, 10, 3]
    big = [Page("title", "d" * EMBED_DESCRIPTION_MAX) for _ in range(3)]
    grouped = batches(big)
    assert [len(b) for b in grouped] == [1, 1, 1]
    for batch in grouped:
        assert len(batch) <= EMBEDS_PER_MESSAGE
        assert sum(p.size for p in batch) <= MESSAGE_CHARS_MAX
    assert batches([]) == []


def test_the_change_log_ships_inside_the_package():
    shipped = resources.files("vezina").joinpath(changelog.RESOURCE)
    assert shipped.is_file()
    log = changelog.load()
    assert log.baseline == "1.2.1"  # the release before the newest (v1.2.1)
    assert log.baseline in log.versions()
    assert log.versions()[:4] == ["1.2.2", "1.2.1", "1.2", "1.1"]
    assert [s.version for s in log.since_baseline()] == ["1.2.2"]  # the newest release
    upcoming, current, tagged = log.find("1.2.2"), log.find("1.2.1"), log.find("1.2")
    assert upcoming is not None and upcoming.announcement
    assert current is not None and current.announcement
    assert tagged is not None and tagged.announcement
    for section in [upcoming, current, tagged]:
        for page in section_pages(section) + section_pages(section, announcement=True):
            assert len(page.description) <= EMBED_DESCRIPTION_MAX
        assert "<!--" not in section.notes + section.announcement
