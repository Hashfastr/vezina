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

Speed: all plain terms of a list are compiled into ONE regex, a trie of the
terms' letter patterns (shared prefixes are tried once), so a message is
scanned once per list however long it is; the term behind a match is looked
up only on a hit. Normalizing is cached, so the detectors share it.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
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


def _term_tokens(term: str) -> list[str]:
    """Regex pieces for a plain term: 'faggot' -> ['f+', 'a+', 'g{2,}', 'o+', 't+']."""
    parts = []
    for m in re.finditer(r"(.)\1*", _collapse(_clean(term))):
        char, count = m.group(1), len(m.group())
        if char == " ":
            parts.append(" ")
        else:
            parts.append(re.escape(char) + ("+" if count == 1 else f"{{{count},}}"))
    return parts


def _term_body(term: str) -> str:
    """Regex body for a plain term: 'faggot' -> 'f+a+g{2,}o+t+'."""
    return "".join(_term_tokens(term))


_END = ""  # trie key marking that a term ends at this node


def _trie_regex(token_lists: list[list[str]]) -> str:
    """One regex matching any of the token sequences, shared prefixes factored out:
    ['f+','a+','g+'] and ['f+','a+','t+'] -> 'f+a+(?:g+|t+)'."""
    trie: dict = {}
    for tokens in token_lists:
        node = trie
        for token in tokens:
            node = node.setdefault(token, {})
        node[_END] = {}
    return _emit(trie)


def _emit(node: dict) -> str:
    alternatives = [token + _emit(child) for token, child in sorted(node.items()) if token]
    if not alternatives:
        return ""
    if _END in node:  # a term may stop here, or go on to a longer one
        return "(?:" + "|".join(alternatives) + ")?"
    if len(alternatives) == 1:
        return alternatives[0]
    return "(?:" + "|".join(alternatives) + ")"


@lru_cache(maxsize=4096)
def _whole(body: str) -> re.Pattern[str]:
    return re.compile(body + _PLURAL)


@lru_cache(maxsize=512)
def _prepare(text: str) -> tuple[str, tuple[str, ...]]:
    """(normalized text, joined single-letter runs); shared by every list's matcher."""
    runs = tuple(_collapse(r) for r in _spaced_runs(_clean(text)))
    return normalize(text), runs


class WordMatcher:
    """Matches a word list against message text after normalization."""

    def __init__(self, terms: frozenset[str] | set[str]):
        self._regexes: list[tuple[str, re.Pattern[str]]] = []
        # first letter -> (term, body): finds the term behind a combined-regex hit
        self._by_first: dict[str, list[tuple[str, str]]] = defaultdict(list)
        tokens_of: list[list[str]] = []
        for term in sorted(terms):
            if term.startswith(REGEX_PREFIX):
                self._regexes.append((term, re.compile(term[len(REGEX_PREFIX) :])))
            elif tokens := _term_tokens(term):
                tokens_of.append(tokens)
                self._by_first[tokens[0][0]].append((term, "".join(tokens)))
        self._bounded: re.Pattern[str] | None = None
        self._unbounded: re.Pattern[str] | None = None
        if tokens_of:
            body = _trie_regex(tokens_of)
            self._bounded = re.compile(rf"\b(?:{body}){_PLURAL}\b")  # whole normalized text
            self._unbounded = re.compile(rf"(?:{body}){_PLURAL}")  # inside joined letter runs

    def _term_for(self, matched: str) -> str:
        for term, body in self._by_first[matched[0]]:
            if _whole(body).fullmatch(matched):
                return term
        return matched  # unreachable: the combined regex is the union of the terms

    def find(self, text: str) -> str | None:
        """Return the list term found first in `text`, or None."""
        normalized, runs = _prepare(text)
        if self._bounded is not None and self._unbounded is not None:
            if m := self._bounded.search(normalized):
                return self._term_for(m.group())
            for run in runs:
                if m := self._unbounded.search(run):
                    return self._term_for(m.group())
        for term, pattern in self._regexes:
            if pattern.search(normalized) or any(pattern.search(r) for r in runs):
                return term
        return None

    def count(self, text: str) -> int:
        """How many times list terms occur in `text` ("shit shit" is 2)."""
        normalized, runs = _prepare(text)
        total = sum(len(pattern.findall(normalized)) for _, pattern in self._regexes)
        if self._bounded is not None and self._unbounded is not None:
            total += len(self._bounded.findall(normalized))
            for run in runs:  # "a s s" is already counted as "ass"; "ana s s" is not
                extra = len(self._unbounded.findall(run)) - len(self._bounded.findall(run))
                total += max(0, extra)
        return total


def datasets_dir(configured: str | Path | None) -> Path:
    """`[moderation] datasets_dir`, or datasets/ in the checkout when unset."""
    return Path(configured) if configured else DATA_DIR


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

    @property
    def pg13(self) -> frozenset[str]:
        """Terms that get a message removed with a warning (pg13_word)."""
        return (self.slurs | self.nsfw | self.custom_add) - self.custom_remove

    @classmethod
    def load(cls, data_dir: str | Path | None = None) -> Wordlists:
        data_dir = datasets_dir(data_dir)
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
