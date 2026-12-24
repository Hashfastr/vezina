"""custom.txt edits for /wordlist, and which list a text matches. Pure apart
from `read_lines`/`write_lines`.

custom.txt (in the datasets dir, git-ignored) holds one entry per line:
`term` adds a term (removed with a warning, like slurs.txt/nsfw.txt);
`-term` switches a shipped term off in every list. Adding a word that was
switched off deletes its `-term` line, and removing a custom word deletes its
line, so the file never holds both. Adding a `re:` entry that ran out of time
too often (`wordlists.timed_out_entries`) switches it back on: the caller
calls `wordlists.reenable_regex` when `add` reports a change.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from vezina.moderation.wordlists import (
    CUSTOM_FILE,
    REGEX_PREFIX,
    Wordlists,
    WordMatcher,
    normalize,
    regex_problem,
    timed_out_entries,
)

TERM_MAX = 100
TERM_MIN_LETTERS = 3  # shorter plain terms ("ho") would hit ordinary words
HEADER = (
    "# Local word list changes, written by /wordlist (git-ignored).\n"
    "# term: removed with a warning. -term: switches a shipped term off.\n"
)
# What a match in each list does, for /wordlist check (shipped file names).
EFFECTS = {
    "severe": "severe.txt: mute + delete",
    "slurs": "slurs.txt: removed + warning",
    "nsfw": "nsfw.txt: removed + warning",
    "custom": "custom.txt: removed + warning",
    "report": "report.txt: reported only",
    "profanity": "profanity.txt: counted",
}
BLOCKING = ("severe", "slurs", "nsfw", "custom")
BACK_ON = "It had been switched off for running too long on messages; it's on again."


class TermError(ValueError):
    """A term /wordlist can't store; the message is shown to the moderator."""


def clean_term(raw: str) -> str:
    """The term as stored: whitespace collapsed, lowercased (regexes kept as typed)."""
    term = " ".join(raw.split())
    if term.startswith(REGEX_PREFIX):
        if len(term) > TERM_MAX:  # before the (slower) probe
            raise TermError(f"Keep it under {TERM_MAX} characters.")
        if problem := regex_problem(term[len(REGEX_PREFIX) :]):
            raise TermError(problem)
    else:
        term = term.casefold()
        if term.startswith(("#", "-")):
            raise TermError("A word can't start with `#` or `-`.")
        if len(normalize(term).replace(" ", "")) < TERM_MIN_LETTERS:
            raise TermError(f"Use at least {TERM_MIN_LETTERS} letters (or a `re:` regex).")
    if len(term) > TERM_MAX:
        raise TermError(f"Keep it under {TERM_MAX} characters.")
    return term


def lists_of(words: Wordlists) -> dict[str, frozenset[str]]:
    """Each list's active terms (custom removals applied), by EFFECTS key."""
    removed = words.custom_remove
    return {
        "severe": words.severe - removed,
        "slurs": words.slurs - removed,
        "nsfw": words.nsfw - removed,
        "custom": words.custom_add - removed,
        "report": words.report - removed,
        "profanity": words.profanity - removed,
    }


def shipped_lists(words: Wordlists) -> dict[str, frozenset[str]]:
    """The shipped files' terms, removals not applied (what `-term` can switch off)."""
    return {
        "severe": words.severe,
        "slurs": words.slurs,
        "nsfw": words.nsfw,
        "report": words.report,
        "profanity": words.profanity,
    }


def check(words: Wordlists, text: str) -> list[tuple[str, str]]:
    """(list, matched term) for every list `text` matches; profanity gives the count."""
    found = []
    for name, terms in lists_of(words).items():
        matcher = WordMatcher(terms)
        if name == "profanity":
            if count := matcher.count(text):
                found.append((name, f"{count}x"))
        elif term := matcher.find(text):
            found.append((name, term))
    return found


def switched_off(words: Wordlists) -> list[tuple[str, str]]:
    """(list, `re:` entry) for every listed entry switched off for running out
    of time (`timed_out_entries`): `check` can't match those."""
    off = timed_out_entries()
    return [(name, term) for name, terms in lists_of(words).items() for term in sorted(terms & off)]


@dataclass(frozen=True)
class Change:
    lines: list[str]  # custom.txt after the change
    changed: bool
    message: str  # for the moderator (ephemeral)


def _entries(lines: list[str]) -> list[str]:
    return [line.strip() for line in lines]


def add(lines: list[str], term: str, words: Wordlists) -> Change:
    """Block `term`: undo an earlier removal, else append it (unless a blocking
    list already catches it; a `re:` entry only when listed exactly). A `re:`
    entry that was switched off for running out of time is a change even when
    already listed: the caller switches it back on."""
    entries = _entries(lines)
    back_on = term in timed_out_entries()
    note = f" {BACK_ON}" if back_on else ""
    if f"-{term}" in entries:
        kept = [line for line, e in zip(lines, entries, strict=True) if e != f"-{term}"]
        return Change(kept, True, "Restored: it's blocked again." + note)
    if term in entries:
        return Change(lines, back_on, "Already on the custom list." + note)
    active = lists_of(words)
    for name in BLOCKING:
        if term.startswith(REGEX_PREFIX):
            hit = term if term in active[name] else None
        else:
            hit = WordMatcher(active[name]).find(term)
        if hit:
            return Change(lines, back_on, f"Already blocked by {name}.txt (||{hit}||)." + note)
    added = "Added: messages with it are removed with a warning."
    return Change([*lines, term], True, added + note)


def remove(lines: list[str], term: str, words: Wordlists) -> Change:
    """Unblock `term`: delete its custom line and/or switch the shipped term off."""
    entries = _entries(lines)
    new = [line for line, e in zip(lines, entries, strict=True) if e != term]
    notes = ["Removed from the custom list."] if len(new) != len(lines) else []
    shipped = [name for name, terms in shipped_lists(words).items() if term in terms]
    if shipped and f"-{term}" not in entries:
        new.append(f"-{term}")
        notes.append("Switched off in " + ", ".join(f"{n}.txt" for n in shipped) + ".")
    if notes:
        return Change(new, True, " ".join(notes))
    if shipped:
        return Change(lines, False, "Already switched off.")
    hits = [(n, t) for n, t in check(words, term) if n in BLOCKING]
    if hits:
        name, hit = hits[0]
        return Change(
            lines, False, f"Not a listed term; it matches ||{hit}|| in {name}.txt. Remove that."
        )
    return Change(lines, False, "Not on any list.")


def custom_path(data_dir: Path) -> Path:
    return data_dir / CUSTOM_FILE


def read_lines(path: Path) -> list[str]:
    """custom.txt's lines, or a fresh header when it doesn't exist yet."""
    if not path.exists():
        return [str(line) for line in HEADER.splitlines()]
    return path.read_text(encoding="utf-8").splitlines()


def write_lines(path: Path, lines: list[str]) -> None:
    """Write atomically: a temp file in the same directory, then replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
