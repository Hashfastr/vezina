"""Vertical spam (WARN): messages that waste screen height. Pure.

Each line of the message (``` code blocks don't count: a block becomes one
ordinary text line) is one of
  - blank: no visible word. Whitespace, invisible characters (zero-width,
    Braille blank, Hangul fillers, ...) and lone markdown (`** **`, `_ _`,
    `~~ ~~`, `|| ||`, `> `, `# `, `-# `) are not words;
  - short: 1 to 5 words (a word is any whitespace-separated token with a
    visible character other than markdown `*_~|>#`, so "🔥" and "." count);
  - text: 6 words or more.

The message is vertical spam when either
  - extra blank lines >= `[moderation] vertical_blank_lines` (5). A blank run
    between two lines counts all its lines but the first, since one blank line
    between paragraphs is normal; a run at the start or end counts fully.
    So paragraphs separated by single blank lines never count, double gaps
    count one each, and 6 blank lines in a row count 5; or
  - short lines >= `[moderation] vertical_short_lines` (8), e.g. one word per
    line. Blank lines don't count here.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from vezina.moderation.detectors import MessageInfo, Severity, UserHistory, Verdict

SHORT_LINE_WORDS = 5
_CODE_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_CODE = "\ue000"  # stands in for a code block: makes its line a text line
_NEWLINE = re.compile(r"\r\n|\r|\n")
_SUBTEXT = re.compile(r"(?:^|\s)-#(?=\s|$)")  # "-# " small-text prefix
_MARKDOWN = frozenset("*_~|>#")
# Visible-looking nothing that isn't whitespace or a format (Cf) character.
_BLANK_CHARS = frozenset("\u2800\u3164\u115f\u1160\uffa0\u034f\u17b4\u17b5")


@dataclass(frozen=True)
class LineCounts:
    extra_blank: int
    short: int


def _invisible(c: str) -> bool:
    return c in _BLANK_CHARS or unicodedata.category(c) in ("Cf", "Mn", "Me")


def words(line: str) -> int:
    """Visible words in one line (lone markdown and invisible characters aren't)."""
    line = "".join(" " if c.isspace() or _invisible(c) else c for c in line)
    line = _SUBTEXT.sub(" ", line)
    return sum(1 for token in line.split() if not set(token) <= _MARKDOWN)


def count_lines(content: str) -> LineCounts:
    """Extra blank lines and short lines in `content` (see the module docstring)."""
    lines = _NEWLINE.split(_CODE_BLOCK.sub(_CODE, content))
    sizes = [SHORT_LINE_WORDS + 1 if _CODE in line else words(line) for line in lines]
    short = sum(1 for n in sizes if 0 < n <= SHORT_LINE_WORDS)
    extra, run, seen_text = 0, 0, False
    for n in sizes:
        if n == 0:
            run += 1
            continue
        if run:
            extra += run - 1 if seen_text else run
        run, seen_text = 0, True
    extra += run  # trailing run (or a message with no words at all)
    return LineCounts(extra, short)


class VerticalSpamDetector:
    name = "vertical_spam"

    def __init__(self, blank_lines: int, short_lines: int):
        self.blank_lines = blank_lines
        self.short_lines = short_lines

    def check(self, msg: MessageInfo, history: UserHistory) -> Verdict | None:
        if "\n" not in msg.content and "\r" not in msg.content:
            return None
        counts = count_lines(msg.content)
        if counts.extra_blank >= self.blank_lines:
            reason = f"{counts.extra_blank} extra blank lines"
        elif counts.short >= self.short_lines:
            reason = f"{counts.short} short lines"
        else:
            return None
        return Verdict(Severity.WARN, reason, self.name, (msg.message_id,))
