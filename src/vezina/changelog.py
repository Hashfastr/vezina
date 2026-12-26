"""Vezina's change log (`changelog.md`, shipped inside the package): parsing and
splitting into Discord embeds for /change-log (cogs.changelog). Pure, apart
from `load`.

The file holds one "## <version> ..." section per release, newest first (the
version is the heading's first word). A "### Announcement" subsection is the
short member-facing version. `<!-- baseline: X -->` names the last tagged
release: "changes since the last release" are the sections above X's.
HTML comments are never shown.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from importlib import resources

from vezina.posts import COMMENT
from vezina.services.text import EMBED_DESCRIPTION_MAX

RESOURCE = "changelog.md"
ANNOUNCEMENT = "Announcement"  # the "### Announcement" subsection
BASELINE_MARKER = re.compile(r"<!--\s*baseline:\s*(\S+)\s*-->")
SUBHEADING = re.compile(r"^###\s+(.*?)\s*$")

# Discord limits
TITLE_MAX = 256
MESSAGE_CHARS_MAX = 6000  # titles + descriptions of every embed in one message
EMBEDS_PER_MESSAGE = 10


@dataclass(frozen=True)
class Section:
    version: str
    heading: str  # the "## " line's text, e.g. "1.1 (release candidate, ...)"
    notes: str  # everything but the announcement
    announcement: str


@dataclass(frozen=True)
class Changelog:
    sections: tuple[Section, ...]  # newest first
    baseline: str | None  # the last tagged release, if marked

    def versions(self) -> list[str]:
        return [s.version for s in self.sections]

    def find(self, version: str) -> Section | None:
        wanted = version.strip().lower().removeprefix("v")
        return next((s for s in self.sections if s.version.lower() == wanted), None)

    def since_baseline(self) -> tuple[Section, ...]:
        """The sections above the baseline's (every one without a baseline)."""
        versions = self.versions()
        if self.baseline is None or self.baseline not in versions:
            return self.sections
        return self.sections[: versions.index(self.baseline)]


def split_announcement(body: str) -> tuple[str, str]:
    """(notes, announcement): the "### Announcement" subsection runs to the
    next "### " heading or the end."""
    notes: list[str] = []
    announcement: list[str] = []
    in_announcement = False
    for line in body.splitlines():
        if heading := SUBHEADING.match(line):
            in_announcement = heading.group(1) == ANNOUNCEMENT
            if in_announcement:
                continue
        (announcement if in_announcement else notes).append(line)
    return "\n".join(notes).strip(), "\n".join(announcement).strip()


def parse(text: str) -> Changelog:
    marker = BASELINE_MARKER.search(text)
    text = COMMENT.sub("", text)
    sections: list[Section] = []
    heading: str | None = None
    body: list[str] = []

    def close() -> None:
        if heading is not None:
            notes, announcement = split_announcement("\n".join(body))
            sections.append(Section(heading.split()[0], heading, notes, announcement))

    for line in text.splitlines():
        if line.startswith("## ") and line[3:].strip():
            close()
            heading, body = line[3:].strip(), []
        elif heading is not None:
            body.append(line)
    close()
    return Changelog(tuple(sections), marker.group(1) if marker else None)


def load() -> Changelog:
    """The change log shipped with the package."""
    return parse(resources.files("vezina").joinpath(RESOURCE).read_text(encoding="utf-8"))


def render(markdown: str) -> str:
    """Embed-ready text: "### Heading" lines become bold lines."""
    lines = []
    for line in markdown.splitlines():
        heading = SUBHEADING.match(line)
        lines.append(f"**{heading.group(1)}**" if heading else line)
    return "\n".join(lines).strip()


def split_text(text: str, limit: int = EMBED_DESCRIPTION_MAX) -> list[str]:
    """`text` in chunks of at most `limit` characters, cut between lines where
    possible (a longer line is cut where it must); a blank text gives none."""
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current.strip():
        chunks.append(current)
    return [c.strip("\n") for c in chunks if c.strip()]


@dataclass(frozen=True)
class Page:
    """One embed: its title and description."""

    title: str
    description: str

    @property
    def size(self) -> int:
        return len(self.title) + len(self.description)


def section_pages(section: Section, *, announcement: bool = False) -> list[Page]:
    """`section` (its notes, or its announcement) as embeds within Discord's
    limits; continuation embeds say so in their title."""
    if announcement:
        title, text = f"Vezina {section.version}: announcement for members", section.announcement
    else:
        title, text = f"Vezina {section.heading}", section.notes
    chunks = split_text(render(text)) or ["(nothing listed)"]
    return [
        Page((title if i == 0 else f"{title} (continued)")[:TITLE_MAX], chunk)
        for i, chunk in enumerate(chunks)
    ]


def batches(pages: list[Page]) -> list[list[Page]]:
    """`pages` grouped into messages: at most EMBEDS_PER_MESSAGE embeds and
    MESSAGE_CHARS_MAX characters each, in order."""
    out: list[list[Page]] = []
    size = 0
    for page in pages:
        if not out or len(out[-1]) >= EMBEDS_PER_MESSAGE or size + page.size > MESSAGE_CHARS_MAX:
            out.append([])
            size = 0
        out[-1].append(page)
        size += page.size
    return out
