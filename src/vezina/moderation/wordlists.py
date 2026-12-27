"""Word lists and evasion-resistant text normalization for moderation.

Pipeline (see `normalize`):
  1. `unmask.fold_word_confusables`: lowercase, lookalike letters as Latin
     ones (small capitals, dotless i, regional indicators, enclosed letters;
     Cyrillic/Greek only in a token that disguises a Latin word, so real
     Russian/Greek words stay as they are), accents and invisible characters
     dropped
  2. leetspeak: 0->o 1->i 3->e 4->a 5->s 7->t @->a $->s !->i
     (symbols only inside a word, so "hello!" stays "hello")
  3. Discord formatting inside a word goes ("xx**yyyy**" is one word);
     every run of other characters becomes a single space
  4. runs of single letters are joined: "f . a . g" / "n i g" -> "fag" / "nig"
  5. a letter or digit repeated 3+ times is cut to two: "fagggg" -> "fagg"
     (a long run of one character made the term regex backtrack quadratically)

Word list files hold one term per line; lines starting with `#` are comments
and blank lines are ignored. Plain terms are normalized the same way and matched on word
boundaries, so "ass" does not fire on "classic". Inside a plain term a single
letter matches any repetition and a doubled letter requires at least two
("nigger" matches "niiggger" but not "Niger"); a plural "s"/"es"/"z" suffix is
allowed. Lines starting with `re:` are regexes (the `regex` package) applied
to the normalized text, for cases a plain term cannot express. They scan the
whole text with a time limit (REGEX_TIMEOUT); one that fails to compile or is
slow on probe text (`regex_problem`: nested repeats like `(a+)+$` or
`(\\d|\\d\\d)+$`) is dropped and logged. Running out of time on a message counts
as no match there (a GC pause or a busy CPU can cause it); an entry that does
so REGEX_STRIKES times within REGEX_STRIKE_WINDOW is switched off
(`timed_out_entries`) until restart or a moderator adds it again
(`reenable_regex`), and logged as an error.

Speed: all plain terms of a list are compiled into ONE regex, a trie of the
terms' letter patterns (shared prefixes are tried once), so a message is
scanned once per list however long it is; the term behind a match is looked
up only on a hit. Normalizing is cached, so the detectors share it.
"""

from __future__ import annotations

import logging
import re
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import regex

from vezina.moderation.unmask import fold_word_confusables

log = logging.getLogger(__name__)

# datasets/ at the repository root (the bot runs from a checkout); `[moderation]
# datasets_dir` points elsewhere. custom.txt there is written by /wordlist.
DATA_DIR = Path(__file__).resolve().parents[3] / "datasets"
CUSTOM_FILE = "custom.txt"
REGEX_PREFIX = "re:"
REGEX_PROBE_LENGTH = 4000  # characters of probe text: Discord's longest message
REGEX_TIMEOUT = 0.05  # seconds one `re:` entry may spend on one text
REGEX_STRIKES = 3  # time-outs within REGEX_STRIKE_WINDOW that drop an entry
REGEX_STRIKE_WINDOW = 600.0  # seconds
REGEX_PROBE_BUDGET = 0.2  # seconds all probe texts together may take

_LEET = str.maketrans("013457@$!", "oieastasi")
_TRAILING_PUNCT = "!?.,;:"
_SPACED_RUN = re.compile(r"\b[a-z0-9](?: [a-z0-9]){2,}\b")
_LONG_REPEAT = re.compile(r"([a-z0-9])\1{2,}")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
# Discord formatting inside a word renders as one word ("xx**yyyy**",
# "xx||yyyy||", "x*y*zzzz", "xx__yyyy__"): the marks go, not become a space. A
# single "_" stays a separator: it shows, as in "snake_case".
# Possessive (++): a plain `(?:[*~|`]+|...)+` tries every split of a run of marks
# not followed by a letter ("yay~~~..."): 2^n steps, a frozen event loop.
_INTRAWORD_MARKDOWN = re.compile(r"(?<=[^\W_])(?:[*~|`]|_{2,})++(?=[^\W_])")
_PLURAL = r"(?:e?s|z)?"


def _leet_token(token: str) -> str:
    core = token.rstrip(_TRAILING_PUNCT)
    return core.translate(_LEET) + token[len(core) :]


def _clean(text: str) -> str:
    """Steps 1-3 of the pipeline: lowercase ASCII words separated by single spaces."""
    # invisible characters go, so "b\u200badword" reads as one word
    text = fold_word_confusables(text)
    text = " ".join(_leet_token(t) for t in text.split())
    text = _INTRAWORD_MARKDOWN.sub("", text)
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


_PROBE_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
_PROBE_LETTERS = 12
# runs every regex is probed with: a class (`\d`, `\w`, `\s`) shows no letter it matches
_PROBE_CLASS_UNITS = ("a", "2", "a1", "a ")
SLOW_REGEX = (
    "That regex can take too long on some messages (nested repeats like `(a+)+` "
    "or overlapping choices like `(a|aa)+` backtrack); write it without them."
)
# `re:` entries that ran out of time REGEX_STRIKES times: off until the bot restarts
_timed_out: set[str] = set()
# `re:` entry -> monotonic times of its recent time-outs
_strikes: dict[str, deque[float]] = defaultdict(deque)
_clock = time.monotonic


def _probe_texts(pattern: str) -> list[str]:
    """Worst-case-shaped texts for `pattern`: long runs of its letters, of
    spaces and of letters, digits and both (_PROBE_CLASS_UNITS), alone, spaced,
    and followed by a character that fails the match."""
    letters = [c for c in dict.fromkeys(pattern.casefold()) if c in _PROBE_ALPHABET]
    letters = letters[:_PROBE_LETTERS]
    n = REGEX_PROBE_LENGTH
    units = [*letters, " ", "".join(letters), " ".join(letters) + " ", *_PROBE_CLASS_UNITS]
    texts = []
    for unit in dict.fromkeys(u for u in units if u):
        run = (unit * (n // len(unit) + 1))[:n]
        texts += [run, run[:-1] + "!", (unit + " ") * (n // (len(unit) + 1))]
    return texts


@lru_cache(maxsize=256)
def regex_problem(pattern: str) -> str | None:
    """Why a `re:` entry's regex can't be used, for the moderator: it doesn't
    compile, or it is slow on probe text. None when it's fine."""
    try:
        compiled = regex.compile(pattern)
    except regex.error as exc:
        return f"Invalid regex: {exc}."
    start = time.perf_counter()
    try:
        for text in _probe_texts(pattern):
            compiled.findall(text, timeout=REGEX_TIMEOUT)
            if time.perf_counter() - start > REGEX_PROBE_BUDGET:
                return SLOW_REGEX
    except TimeoutError:
        return SLOW_REGEX
    return None


def timed_out_entries() -> frozenset[str]:
    """The `re:` entries switched off for running out of time REGEX_STRIKES
    times: off until restart or `reenable_regex`."""
    return frozenset(_timed_out)


def reenable_regex(term: str) -> bool:
    """Switch a timed-out `re:` entry back on with its strikes forgotten (a
    moderator added it again); matchers built from now on use it. Whether it
    was off."""
    _strikes.pop(term, None)
    if term not in _timed_out:
        return False
    _timed_out.discard(term)
    log.warning("word list entry %r switched back on by a moderator", term)
    return True


def _usable_regex(term: str) -> regex.Pattern[str] | None:
    """The compiled regex of a `re:` entry, or None when it's bad."""
    return None if term in _timed_out else _checked_regex(term)


@lru_cache(maxsize=256)
def _checked_regex(term: str) -> regex.Pattern[str] | None:
    """`_usable_regex` without the time-outs; logs a bad entry once."""
    pattern = term[len(REGEX_PREFIX) :]
    if problem := regex_problem(pattern):
        log.warning("word list entry %r dropped: %s", term, problem)
        return None
    return regex.compile(pattern)


class WordMatcher:
    """Matches a word list against message text after normalization."""

    def __init__(self, terms: frozenset[str] | set[str]):
        self.terms = frozenset(terms)
        self._regexes: list[tuple[str, regex.Pattern[str]]] = []
        # first letter -> (term, body): finds the term behind a combined-regex hit
        self._by_first: dict[str, list[tuple[str, str]]] = defaultdict(list)
        tokens_of: list[list[str]] = []
        for term in sorted(terms):
            if term.startswith(REGEX_PREFIX):
                if (compiled := _usable_regex(term)) is not None:
                    self._regexes.append((term, compiled))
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
        for term, pattern in list(self._regexes):
            for piece in (normalized, *runs):
                hits = self._regex_hits(term, pattern, piece, first=True)
                if hits:
                    return term
                if hits is None:  # out of time: a miss in this whole message
                    break
        return None

    def count(self, text: str) -> int:
        """How many times list terms occur in `text` ("shit shit" is 2)."""
        normalized, runs = _prepare(text)
        total = sum(
            self._regex_hits(term, pattern, normalized, first=False) or 0
            for term, pattern in list(self._regexes)
        )
        if self._bounded is not None and self._unbounded is not None:
            total += len(self._bounded.findall(normalized))
            for run in runs:  # "a s s" is already counted as "ass"; "ana s s" is not
                extra = len(self._unbounded.findall(run)) - len(self._bounded.findall(run))
                total += max(0, extra)
        return total

    def counts(self, text: str) -> Counter[str]:
        """`count` per list term ("shit shit fuck" is shit: 2, fuck: 1); the
        values always add up to `count(text)`."""
        normalized, runs = _prepare(text)
        found: Counter[str] = Counter()
        for term, pattern in list(self._regexes):
            if hits := self._regex_hits(term, pattern, normalized, first=False):
                found[term] += hits
        if self._bounded is not None and self._unbounded is not None:
            found.update(self._term_for(m) for m in self._bounded.findall(normalized))
            for run in runs:  # as in `count`: only what the bounded scan missed
                inside = [self._term_for(m) for m in self._unbounded.findall(run)]
                seen = Counter(self._term_for(m) for m in self._bounded.findall(run))
                extra = len(inside) - seen.total()
                missed = []
                for term in inside:  # `inside` less `seen`, in order
                    if seen[term]:
                        seen[term] -= 1
                    else:
                        missed.append(term)
                found.update(missed[: max(0, extra)])
        return found

    def _regex_hits(
        self, term: str, pattern: regex.Pattern[str], text: str, *, first: bool
    ) -> int | None:
        """Matches of a `re:` entry in `text`: 0/1 with `first`, else all; None
        when it ran out of time (counted by `_strike`)."""
        if term in _timed_out:  # dropped by another matcher
            return 0
        try:
            if first:
                return 1 if pattern.search(text, timeout=REGEX_TIMEOUT) else 0
            return len(pattern.findall(text, timeout=REGEX_TIMEOUT))
        except TimeoutError:
            self._strike(term)
            return None

    def _strike(self, term: str) -> None:
        """Record a time-out of `term`; drop it after REGEX_STRIKES within
        REGEX_STRIKE_WINDOW."""
        now = _clock()
        strikes = _strikes[term]
        strikes.append(now)
        while strikes and strikes[0] <= now - REGEX_STRIKE_WINDOW:
            strikes.popleft()
        if len(strikes) < REGEX_STRIKES:
            log.warning(
                "word list entry %r ran over %ss on a message (%d/%d); treated as no match",
                term,
                REGEX_TIMEOUT,
                len(strikes),
                REGEX_STRIKES,
            )
            return
        _timed_out.add(term)
        self._regexes = [(t, p) for t, p in self._regexes if t != term]
        log.error(
            "word list entry %r DISABLED until restart: ran over %ss on %d messages in %ds",
            term,
            REGEX_TIMEOUT,
            len(strikes),
            REGEX_STRIKE_WINDOW,
        )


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
    phishing_domains: SECURITY when clickable, HIGH quoted or only named.
    piracy_domains: WARN (piracy links).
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
    def counted_profanity(self) -> frozenset[str]:
        """profanity.txt less /wordlist removals: what excess cussing and the
        swear jar count."""
        return self.profanity - self.custom_remove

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
