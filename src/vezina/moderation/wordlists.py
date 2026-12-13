"""Word lists and evasion-resistant text normalization for moderation.

Pipeline (see `normalize`):
  1. casefold, map a few Cyrillic/Greek lookalikes, NFKD and strip accents
  2. leetspeak: 0->o 1->i 3->e 4->a 5->s 7->t @->a $->s !->i
     (symbols only inside a word, so "hello!" stays "hello")
  3. every run of other characters becomes a single space
  4. runs of single letters are joined: "f . a . g" / "n i g" -> "fag" / "nig"
  5. a letter repeated 3+ times is cut to two: "fagggg" -> "fagg"

Word list files hold one term per line; lines starting with `#` are comments
and blank lines are ignored. Plain terms are normalized the same way and matched on word
boundaries, so "ass" does not fire on "classic". Inside a plain term a single
letter matches any repetition and a doubled letter requires at least two
("nigger" matches "niiggger" but not "Niger"); a plural "s"/"es"/"z" suffix is
allowed. Lines starting with `re:` are Python regexes applied to the
normalized text, for cases a plain term cannot express.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

# datasets/ at the repository root (the bot runs from a checkout); `[moderation]
# datasets_dir` points elsewhere. custom.txt there is written by /wordlist.
DATA_DIR = Path(__file__).resolve().parents[3] / "datasets"
CUSTOM_FILE = "custom.txt"
REGEX_PREFIX = "re:"

# Cyrillic/Greek letters that look like Latin ones, written as escapes for clarity.
_LOOKALIKES = str.maketrans(
    "\u0430\u0435\u043e\u0440\u0441\u0445\u0443\u0456"
    "\u0458\u0455\u0501\u0261\u03bf\u03b1\u03b9\u03bd",
    "aeopcxyijsdgoaiv",
)
_LEET = str.maketrans("013457@$!", "oieastasi")
_TRAILING_PUNCT = "!?.,;:"
_SPACED_RUN = re.compile(r"\b[a-z0-9](?: [a-z0-9]){2,}\b")
_LONG_REPEAT = re.compile(r"([a-z])\1{2,}")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_PLURAL = r"(?:e?s|z)?"


def _leet_token(token: str) -> str:
    core = token.rstrip(_TRAILING_PUNCT)
    return core.translate(_LEET) + token[len(core) :]


def _clean(text: str) -> str:
    """Steps 1-3 of the pipeline: lowercase ASCII words separated by single spaces."""
    # Format characters (zero-width space/joiners, soft hyphen, ...) are invisible:
    # drop them so "b\u200badword" reads as one word instead of splitting it.
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    text = text.casefold().translate(_LOOKALIKES)
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    text = " ".join(_leet_token(t) for t in text.split())
    return _NON_ALNUM.sub(" ", text).strip()


def _spaced_runs(cleaned: str) -> list[str]:
    """Joined runs of single letters, e.g. "you a f a g" -> ["afag"]."""
    return [m.group().replace(" ", "") for m in _SPACED_RUN.finditer(cleaned)]


def _collapse(text: str) -> str:
    return _LONG_REPEAT.sub(r"\1\1", text)


def normalize(text: str) -> str:
    """Normalize text so common filter-evasion tricks map to plain words."""
    cleaned = _clean(text)
    joined = _SPACED_RUN.sub(lambda m: m.group().replace(" ", ""), cleaned)
    return _collapse(joined)


def load_wordlist(path: str | Path) -> frozenset[str]:
    """Read one term per line, skipping blank lines and `#` comments."""
    terms = set()
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        term = line.strip()
        if term and not term.startswith("#"):
            terms.add(term)
    return frozenset(terms)


def _term_body(term: str) -> str:
    """Regex body for a plain term: 'faggot' -> 'f+a+g{2,}o+t+'."""
    parts = []
    for m in re.finditer(r"(.)\1*", _collapse(_clean(term))):
        char, count = m.group(1), len(m.group())
        if char == " ":
            parts.append(" ")
        else:
            parts.append(re.escape(char) + ("+" if count == 1 else f"{{{count},}}"))
    return "".join(parts)


@dataclass(frozen=True)
class _Pattern:
    term: str
    bounded: re.Pattern[str]  # used on the whole normalized text
    unbounded: re.Pattern[str]  # used inside joined single-letter runs


def _compile(term: str) -> _Pattern:
    if term.startswith(REGEX_PREFIX):
        pattern = re.compile(term[len(REGEX_PREFIX) :])
        return _Pattern(term, pattern, pattern)
    body = _term_body(term)
    return _Pattern(
        term,
        re.compile(rf"\b{body}{_PLURAL}\b"),
        re.compile(rf"{body}{_PLURAL}"),
    )


class WordMatcher:
    """Matches a word list against message text after normalization."""

    def __init__(self, terms: frozenset[str] | set[str]):
        self._patterns = [
            _compile(t) for t in sorted(terms) if t.startswith(REGEX_PREFIX) or _clean(t)
        ]

    def find(self, text: str) -> str | None:
        """Return the first list term found in `text`, or None."""
        cleaned = _clean(text)
        normalized = normalize(text)
        runs = [_collapse(r) for r in _spaced_runs(cleaned)]
        for p in self._patterns:
            if p.bounded.search(normalized) or any(p.unbounded.search(r) for r in runs):
                return p.term
        return None


def load_optional(path: Path) -> frozenset[str]:
    """`load_wordlist`, or nothing when the file doesn't exist (yet)."""
    return load_wordlist(path) if path.exists() else frozenset()


def load_custom(path: Path) -> tuple[frozenset[str], frozenset[str]]:
    """custom.txt: (added terms, removed terms). A line `-term` removes a term
    from the shipped lists; any other line adds one."""
    added, removed = set(), set()
    for term in load_optional(path):
        if term.startswith("-") and len(term) > 1:
            removed.add(term[1:].strip())
        else:
            added.add(term)
    return frozenset(added), frozenset(removed)


@dataclass(frozen=True)
class Wordlists:
    """All moderation data files, loaded together.

    severe:   HIGH (timeout, delete, ping): the f-slur and hard-R n-word.
    report:   LOW (quiet report): threats, fighting language.
    slurs, nsfw, custom_add: WARN (delete, warn the member, alert moderators):
              slurs and language beyond PG-13; custom_add from /wordlist add.
    custom_remove: terms /wordlist remove took out of the lists above.
    profanity: mild swearing allowed at PG-13 ("fuck" is the ceiling); only
              many of them in one message counts (excess cussing).
    phishing_domains: HIGH. piracy_domains: WARN (piracy links).
    """

    severe: frozenset[str]
    report: frozenset[str]
    phishing_domains: frozenset[str]
    slurs: frozenset[str] = frozenset()
    nsfw: frozenset[str] = frozenset()
    profanity: frozenset[str] = frozenset()
    piracy_domains: frozenset[str] = frozenset()
    custom_add: frozenset[str] = frozenset()
    custom_remove: frozenset[str] = frozenset()

    @classmethod
    def load(cls, data_dir: str | Path | None = None) -> Wordlists:
        data_dir = Path(data_dir) if data_dir else DATA_DIR
        added, removed = load_custom(data_dir / CUSTOM_FILE)

        def domains(name: str) -> frozenset[str]:
            return frozenset(d.casefold().strip(".") for d in load_optional(data_dir / name))

        return cls(
            severe=load_wordlist(data_dir / "severe.txt"),
            report=load_wordlist(data_dir / "report.txt"),
            phishing_domains=domains("phishing_domains.txt"),
            slurs=load_optional(data_dir / "slurs.txt"),
            nsfw=load_optional(data_dir / "nsfw.txt"),
            profanity=load_optional(data_dir / "profanity.txt"),
            piracy_domains=domains("piracy_domains.txt"),
            custom_add=added,
            custom_remove=removed,
        )
