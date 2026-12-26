"""Whether a member's message thanks or insults Vezina itself. Pure.

The phrases are datasets/praise.txt and datasets/insults.txt, in the word-list
format of vezina.moderation.wordlists (`re:` lines too; datasets/README.md),
where the word `vezina` stands for the bot. Only the member's own words are
read: code, quoted lines ("> ") and quoted spans ("…", “…”) are left out. A
message is read sentence by sentence (a line break or . ! ? ; … ends one) and
each sentence clause by clause (a comma, colon or dash ends one), normalized
like the word lists (`normalize`: leetspeak, accents, spacing, repeated
letters), with the bot's names written `vezina`: "Vezina", the [praise]
aliases, its server nickname (`names`) and its or its role's @mention
(`bot_ids`). Other mentions read as "someone".

The Vezina Trophy is not the bot: every name in a message about awards
(AWARD_WORDS: "Hart", "finalists", "voters"), a name right after a word like
"the", "his", "your", "won" or a possessive (BEFORE_TROPHY: "the Vezina",
"Hellebuyck's Vezina"), right before one like "trophy", "voting", "race",
"winner" or "calibre" or its plural (AFTER_TROPHY: "Vezina-calibre", "Vezina
debates"), and a plural ("two Vezinas") read as "trophy".

A phrase with `vezina` matches anywhere in a clause ("god i hate vezina"); a
`re:` line is matched as written over the clauses naming the bot. A bare
phrase ("thanks", "good bot", "fuck off") is said to the bot
- right before or after its name in a clause, small words between aside
  ("thanks vezina", "Vezina lol thanks"), unless the name is the subject of a
  verb after it (SUBJECT_VERBS: "thanks Vezina is down") or, for a phrase
  after it, talked about after a word like "for" or "ask" (OBJECT_MARKERS:
  "Helly for Vezina thank you");
- at the start of a clause ending with the name, when nothing or a complement
  follows the phrase (COMPLEMENT_WORDS: "thanks for the stats vezina"; not
  "thank you Helly Vezina"), unless the name is talked about ("shut up about
  Vezina");
- in the clauses around one that is only the name, as if no comma were
  between them ("Vezina, thanks", "thanks for the stats, Vezina"); the name in
  another clause ("thanks, Vezina is down") or after "and" isn't;
- as a whole clause next to one said to the bot ("thanks Vezina, fuck you");
- as a whole sentence in a message aimed at the bot: a reply to one of its
  messages (`replied`), one opening with its @mention ("@Vezina can you post
  the lineup? ty"), or one with a sentence that is only its name ("Vezina!
  Thank you!"; not the echo question "Vezina? Thanks").
Small words at either end of a phrase don't count (FILLER_WORDS: "lol
thanks", "thanks man"). An insult anywhere beats praise ("thanks for nothing
vezina").
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from vezina.config import PRAISE_NAME_LEAST
from vezina.moderation.wordlists import REGEX_PREFIX, WordMatcher, load_optional, normalize

log = logging.getLogger(__name__)

PRAISE = "praise"
INSULT = "insult"
PRAISE_FILE = "praise.txt"
INSULTS_FILE = "insults.txt"
BOT_NAME = "vezina"  # the bot in the phrase lists and in a read sentence
TROPHY = "trophy"  # a name that is the Vezina Trophy, in a read sentence
SOMEONE = "someone"  # any other mention (a member, a role, a channel)
NUMBER = "number"  # 2020, 3rd, 2x: "his 3rd Vezina" (leetspeak would make "erd")
SKIPPED_MAX = 3  # small words between a name and its phrase: "Vezina lol ok thanks"

_RUNS = re.compile(r"(.)\1*")


def _letters(word: str) -> str:
    """A regex for `word` as the word lists read a term: a single letter
    matches any run of it, a doubled one two or more ("lol" matches "loool",
    "too" matches "tooo" but not "to")."""
    return "".join(
        re.escape(m[1]) + ("+" if len(m[0]) == 1 else "{2,}") for m in _RUNS.finditer(word)
    )


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# Normalized words, compared as they are ("to" is not "too"):
# a message with one of these is about awards: every name in it is the trophy
AWARD_WORDS = _words(
    "trophy trophies award awards voting voter voters ballot ballots finalist finalists "
    "nominee nominees nomination nominations nominated "
    "hart norris calder selke jennings smythe masterton byng"
)
# right before a name: "the Vezina", "his 3rd Vezina", "Hellebuyck's Vezina", "your Vezina"
BEFORE_TROPHY = _words(
    "the a an his her their its your ur our my another every any one first second third "
    f"next last {NUMBER} s "
    "win wins won winning deserve deserves deserved deserving reigning defending former "
    "george georges back consecutive straight"
)
# right after a name, or its plural: "Vezina Trophy", "Vezina voting", "Vezina-calibre",
# "Vezina's", "Vezina debates"
AFTER_TROPHY = _words(
    "trophy trophies voting vote votes voted voter voters ballot ballots race races "
    "winner winners winning win wins finalist finalists favourite favourites favorite "
    "favorites fav fave favs frontrunner frontrunners front candidate candidates candidacy "
    "contender contenders contention consideration calibre caliber worthy level type "
    "quality material season seasons szn year years campaign case odds award awards nod nods "
    "nomination nominations nominee nominees nominated shortlist conversation convo talk "
    "talks chatter discussion discussions debate debates discourse argument arguments buzz "
    "hype takes snub snubs snubbed ranking rankings chance chances pace form numbers stats "
    "goalie goalies goaltender goaltenders goaltending netminder netminders netminding tendy "
    "tender honors honours incoming bound lock locks locked pick picks prediction predictions "
    "money ceremony committee points vibes mode performance performances run push esque like "
    "going goes being getting s"
)
AFTER_TROPHY_PAIRS = frozenset({("thanks", "to")})  # "Vezina thanks to his defence"
# before a name: it is talked about, not to ("shut up about Vezina", "I'll ask Vezina")
OBJECT_MARKERS = _words(
    "about to for with of from at on in by than and or like into against vs versus "
    "ask asking use using check checking try trying blame blaming tell telling "
    "ping pinging trust trusting"
)
# right after a name: it is the subject, talked about ("thanks, Vezina is down";
# "isn't" reads "isn t", "it'll" "it ll"), unless asked something ("Vezina can you")
SUBJECT_VERBS = _words(
    "is isn isnt was wasn wasnt are aren arent were weren werent am been "
    "has hasn hasnt had hadn hadnt will won wont would wouldn wouldnt "
    "can cant cannot could couldn couldnt should shouldn shouldnt shall might may must "
    "does doesn doesnt did didn didnt ll ain aint "
    "said says posted posts keeps kept went got gets seems seemed looks looked "
    "needs needed knows knew thinks thought works worked broke crashed died"
)
YOU = _words("you u ya")
# right after a phrase before the name: what it is for, not whom ("thanks for the
# stats, Vezina", "great job tonight Vezina"; not "thank you Helly, Vezina")
COMPLEMENT_WORDS = _words(
    "for on with about at in from as during after since because cause cuz bc "
    "today tonight once already anyway anyways though tho much lots forever"
)
# small words at either end of a phrase, stretched or not ("loool"): "lol thanks",
# "thanks man", "ok fuck off"
FILLER_WORDS = _words(
    "lol lolol lmao lmfao rofl haha hahaha hehe heh ok okay kk oh omg wow aw aww awe yay ah "
    "hey hi hello yo oi oy well um uh hmm man bro dude buddy bud mate pal fam boss my friend "
    "guy too fr tbh honestly seriously really so just please pls plz again also and but "
    "yeah yes ya yep dear"
)
# join what is on either side: "Helly and Vezina" is no name said to
CONJUNCTIONS = _words("and but or nor")
_FILLER = re.compile("|".join(_letters(w) for w in sorted(FILLER_WORDS)))
_SKIPPABLE = re.compile("|".join(_letters(w) for w in sorted(FILLER_WORDS - CONJUNCTIONS)))

_CODE = re.compile(r"```[\s\S]*?```|`[^`\n]+`")
# a quoted line, and all of a ">>> " quote: someone else's words
_QUOTE = re.compile(r"^[ \t]*>>> [\s\S]*|^[ \t]*> .*$", re.MULTILINE)
_QUOTES = '"“”„«»'
_QUOTED = re.compile(f"[{_QUOTES}][^{_QUOTES}\\n]*[{_QUOTES}]")  # "…" on one line
_REFERENCE = re.compile(r"<(?:@[!&]?|#)(\d+)>")  # a member's, role's or channel's mention
_OPENING_MENTION = re.compile(r"\s*<@[!&]?(\d+)>")
# custom emoji, timestamps, slash command mentions, server guide links: not words
_MARKUP = re.compile(r"<a?:\w+:\d+>|<t:-?\d+(?::\w)?>|</[^<>\n]+:\d+>|<id:\w+>")
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)
_NUMBER_WORD = re.compile(r"(?<!\w)(?:\d+(?:st|nd|rd|th|x)|\d{2,})(?!\w)", re.IGNORECASE)
_TYPED_AT = re.compile(r"(?<![\w@<])@(?=\w)")  # "@vezina" typed, not picked: the name
_SENTENCE_END = re.compile(r"(\n|[.!?;…]+(?!\w))")  # kept by split: "?" asks
_CLAUSE_END = re.compile("[,:\u2013\u2014]|\\s-+\\s")  # , : en and em dashes, " - "


def _own_words(text: str) -> str:
    """What the member says themselves: `text` without code, quoted lines and
    quoted spans (`thanks vezina` should get a heart; "fuck you vezina", he said)."""
    text = _CODE.sub(" ", text)
    text = _QUOTE.sub("", text)
    return _QUOTED.sub(" ", text)


def _prepared(text: str, bot_ids: Collection[int]) -> str:
    """`text` without links and markup, the bot's mentions written as its name
    and other mentions as "someone"."""

    def reference(m: re.Match[str]) -> str:
        return f" {BOT_NAME if int(m[1]) in bot_ids else SOMEONE} "

    text = _REFERENCE.sub(reference, text)
    text = _MARKUP.sub(" ", text)
    text = _URL.sub(" ", text)
    text = _NUMBER_WORD.sub(f" {NUMBER} ", text)
    return _TYPED_AT.sub("", text)


@dataclass(frozen=True)
class BotNames:
    """The bot's names as normalized words to look for, repeated letters
    allowed (`_letters`): each name's words, longest names first, and the
    plurals of the one-word names ("Vezinas": trophies)."""

    names: tuple[tuple[re.Pattern[str], ...], ...]
    plural: re.Pattern[str] | None

    def length_at(self, words: Sequence[str], i: int) -> int:
        """How many words from `words[i]` on are one of the names (0: none)."""
        for name in self.names:
            end = i + len(name)
            if end <= len(words) and all(
                p.fullmatch(w) for p, w in zip(name, words[i:end], strict=True)
            ):
                return len(name)
        return 0


@lru_cache(maxsize=64)
def bot_names(names: tuple[str, ...]) -> BotNames:
    """`BotNames` for "vezina" and `names`, normalized; a name of under
    PRAISE_NAME_LEAST letters is left out (a nickname "ty" would be thanks)."""
    found = {tuple(normalize(n).split()) for n in (BOT_NAME, *names)}
    usable = sorted(
        (n for n in found if len("".join(n)) >= PRAISE_NAME_LEAST), key=lambda n: (-len(n), n)
    )
    single = [_letters(n[0]) for n in usable if len(n) == 1]
    plural = re.compile(rf"(?:{'|'.join(single)})(?:e?s|z)") if single else None
    return BotNames(tuple(tuple(re.compile(_letters(w)) for w in n) for n in usable), plural)


def _listed(word: str, words: frozenset[str]) -> bool:
    """Whether `word`, or the singular of it ("snubs", "debates"), is one of `words`."""
    return word in words or (
        word.endswith("s") and (word[:-1] in words or (word.endswith("es") and word[:-2] in words))
    )


def _canonical(words: Sequence[str], names: BotNames, *, about_awards: bool) -> tuple[str, ...]:
    """A normalized clause's `words` with each of the bot's `names` written
    BOT_NAME, or TROPHY where it is the Vezina Trophy (`about_awards`: the
    message is about awards, every name is)."""
    out: list[str] = []
    i = 0
    while i < len(words):
        size = names.length_at(words, i)
        if not size:
            plural = names.plural is not None and names.plural.fullmatch(words[i])
            out.append(TROPHY if plural else words[i])
            i += 1
            continue
        after = tuple(words[i + size : i + size + 2])
        trophy = (
            about_awards
            or (i > 0 and words[i - 1] in BEFORE_TROPHY)
            or (bool(after) and _listed(after[0], AFTER_TROPHY))
            or after in AFTER_TROPHY_PAIRS
        )
        out.append(TROPHY if trophy else BOT_NAME)
        i += size
    return tuple(out)


def _filler_run(words: Sequence[str]) -> int:
    """How many FILLER_WORDS `words` start with."""
    n = 0
    while n < len(words) and _FILLER.fullmatch(words[n]):
        n += 1
    return n


def _skippable_run(words: Sequence[str]) -> int:
    """How many small words (not "and", "but") `words` start with, up to SKIPPED_MAX."""
    n = 0
    while n < min(len(words), SKIPPED_MAX) and _SKIPPABLE.fullmatch(words[n]):
        n += 1
    return n


def _vocative(words: Sequence[str]) -> bool:
    """Whether a clause is only the bot's name, said to it ("Vezina", "hey
    vezina"), not one joined to another ("and Vezina too")."""
    start = _filler_run(words)
    core = words[start : len(words) - _filler_run(words[::-1])]
    only_names = bool(core) and all(w == BOT_NAME for w in core)
    return only_names and CONJUNCTIONS.isdisjoint(words[:start])


def _subject(words: Sequence[str], i: int) -> bool:
    """Whether the name at `words[i]` is the subject of a verb after it
    ("Vezina is down", "vezina lol posted it"), not asked something ("Vezina
    can you…")."""
    rest = words[i + 1 :]
    rest = rest[_filler_run(rest) :]
    return bool(rest) and rest[0] in SUBJECT_VERBS and not (len(rest) > 1 and rest[1] in YOU)


def _object(words: Sequence[str], i: int) -> bool:
    """Whether the name at `words[i]` is talked about, after a word like
    "about", "for", "and" or "ask" (OBJECT_MARKERS), small words between aside."""
    for word in reversed(words[:i]):
        if word in OBJECT_MARKERS:
            return True
        if not _FILLER.fullmatch(word):
            return False
    return False


@dataclass(frozen=True)
class _Sentence:
    """A read sentence: its clauses' canonical words, and whether it asks
    something (ends with "?")."""

    clauses: tuple[tuple[str, ...], ...]
    question: bool

    @property
    def words(self) -> list[str]:
        return [w for clause in self.clauses for w in clause]

    @property
    def only_names(self) -> bool:
        """Only the bot's name, said to it: "Vezina!", "hey vezina", "Vezina, Vezina"."""
        return any(map(_vocative, self.clauses)) and all(
            _vocative(c) or _filler_run(c) == len(c) for c in self.clauses
        )


def _read(text: str, names: BotNames) -> list[_Sentence]:
    """A prepared `text` as sentences of clauses, normalized and canonical."""
    parts = _SENTENCE_END.split(text)
    raw: list[tuple[list[list[str]], bool]] = []
    for i in range(0, len(parts), 2):
        end = parts[i + 1] if i + 1 < len(parts) else ""
        raw.append(([normalize(c).split() for c in _CLAUSE_END.split(parts[i])], "?" in end))
    about_awards = any(not AWARD_WORDS.isdisjoint(w) for clauses, _ in raw for w in clauses)
    return [
        _Sentence(tuple(_canonical(w, names, about_awards=about_awards) for w in clauses), asks)
        for clauses, asks in raw
    ]


class Phrases:
    """One phrase list's matchers. `lines`: the lines with vezina and the `re:`
    lines, for a clause naming the bot. `pairs`: each bare phrase right before
    and after vezina. `whole`: each framed "vezina <phrase> vezina", for words
    that are only the phrase (framed alike)."""

    def __init__(self, terms: Iterable[str]) -> None:
        lines: set[str] = set()
        pairs: set[str] = set()
        whole: set[str] = set()
        self.longest = 0  # words in the longest bare phrase
        self.kept = 0  # most FILLER_WORDS at one end of a bare phrase: "well done", "love ya"
        for term in terms:
            if term.startswith(REGEX_PREFIX):
                lines.add(term)
                continue
            words = normalize(term).split()
            if BOT_NAME in words:
                lines.add(term)
            elif words:
                pairs |= {f"{term} {BOT_NAME}", f"{BOT_NAME} {term}"}
                whole.add(f"{BOT_NAME} {term} {BOT_NAME}")
                self.longest = max(self.longest, len(words))
                self.kept = max(self.kept, _filler_run(words), _filler_run(words[::-1]))
        self.lines = WordMatcher(lines)
        self.pairs = WordMatcher(pairs)
        self.whole = WordMatcher(whole)

    def _is_phrase(self, words: Sequence[str]) -> bool:
        return 0 < len(words) <= self.longest and bool(
            self.whole.find(f"{BOT_NAME} {' '.join(words)} {BOT_NAME}")
        )

    def alone(self, words: Sequence[str]) -> bool:
        """Whether `words` are one bare phrase, FILLER_WORDS around it aside
        ("ok thanks", "well done", "love ya lol")."""
        start = _filler_run(words)
        end = len(words) - _filler_run(words[start:][::-1])
        return any(
            self._is_phrase(words[s:e])
            for s in range(max(0, start - self.kept), start + 1)
            for e in range(end, min(len(words), end + self.kept) + 1)
        )

    def before(self, words: Sequence[str]) -> bool:
        """Whether `words` end with a bare phrase, for the name right after
        them; small words between aside ("thanks lol" vezina)."""
        ends = (len(words) - n for n in range(_skippable_run(words[::-1]) + 1))
        return any(
            self.pairs.find(" ".join([*words[max(0, end - self.longest) : end], BOT_NAME]))
            for end in ends
            if end > 0
        )

    def after(self, words: Sequence[str]) -> bool:
        """Whether `words` start with a bare phrase, for the name right before
        them; small words between aside (vezina "pls shut up")."""
        return any(
            self.pairs.find(" ".join([BOT_NAME, *words[start : start + self.longest]]))
            for start in range(_skippable_run(words) + 1)
            if start < len(words)
        )

    def leads(self, words: Sequence[str]) -> bool:
        """Whether `words` start with a bare phrase followed by small words or
        a complement only (COMPLEMENT_WORDS: "thanks for the stats", not "thank
        you Helly"), for a name after them."""
        start = _filler_run(words)
        for s in range(max(0, start - self.kept), start + 1):
            for e in range(s + 1, min(len(words), s + self.longest) + 1):
                if self._is_phrase(words[s:e]):
                    rest = words[e:]
                    rest = rest[_filler_run(rest) :]
                    if not rest or rest[0] in COMPLEMENT_WORDS:
                        return True
        return False

    def named(self, words: Sequence[str]) -> bool:
        """Whether a clause naming the bot (`words`, not only its name) says
        one of these to it: a line with vezina, a phrase next to a name that
        is neither a subject nor (for a phrase after it) talked about, or a
        phrase leading to a name that ends the clause."""
        if self.lines.find(" ".join(words)):
            return True
        at = [i for i, w in enumerate(words) if w == BOT_NAME]
        for n, i in enumerate(at):
            start = at[n - 1] + 1 if n else 0
            end = at[n + 1] if n + 1 < len(at) else len(words)
            if not _subject(words, i) and self.before(words[start:i]):
                return True
            if not _object(words, i) and self.after(words[i + 1 : end]):
                return True
        last = len(words) - _filler_run(words[::-1]) - 1  # "thanks for the stats vezina lol"
        return words[last] == BOT_NAME and not _object(words, last) and self.leads(words[:last])


class PraiseDetector:
    """Reads members' messages for thanks and insults aimed at the bot."""

    def __init__(self, praise: Iterable[str] = (), insults: Iterable[str] = ()) -> None:
        self.praise = Phrases(praise)
        self.insults = Phrases(insults)
        self.lists = ((INSULT, self.insults), (PRAISE, self.praise))

    @classmethod
    def load(cls, data_dir: Path) -> PraiseDetector:
        """praise.txt and insults.txt from `data_dir` ([moderation]
        datasets_dir); a missing one matches nothing (logged)."""
        lists = []
        for name in (PRAISE_FILE, INSULTS_FILE):
            path = data_dir / name
            if not path.exists():
                log.warning("passive praise: %s is missing, so nothing matches it", path)
            lists.append(load_optional(path))
        return cls(*lists)

    def classify(
        self,
        text: str,
        names: Iterable[str] = (),
        *,
        bot_ids: Collection[int] = (),
        replied: bool = False,
    ) -> str | None:
        """INSULT, PRAISE or None for what a member typed. `names`: what else
        the bot is called ("vezina" always counts); `bot_ids`: whose mentions
        name it (its user, its role); `replied`: the message replies to one of
        its messages."""
        own = _own_words(text)
        sentences = _read(_prepared(own, bot_ids), bot_names(tuple(names)))
        aimed = replied or self._opens_with_mention(own, bot_ids, sentences)
        kinds: set[str] = set()
        plain: list[list[str]] = []  # the sentences not naming the bot
        for sentence in sentences:
            words = sentence.words
            if BOT_NAME not in words:
                plain.append(words)
            elif sentence.only_names:
                aimed = aimed or not sentence.question  # "Vezina! Thanks!", not "Vezina? Thanks"
            else:
                kinds |= self._said(sentence.clauses)
        if aimed:
            kinds |= {k for k, phrases in self.lists if any(map(phrases.alone, plain))}
        return INSULT if INSULT in kinds else PRAISE if PRAISE in kinds else None

    @staticmethod
    def _opens_with_mention(own: str, bot_ids: Collection[int], sentences: list[_Sentence]) -> bool:
        """Whether the message opens with the bot's picked @mention, said to it
        ("@Vezina can you post the lineup?"), not of it ("@Vezina is down")."""
        opening = _OPENING_MENTION.match(own)
        if opening is None or int(opening[1]) not in bot_ids:
            return False
        first = next((s for s in sentences if s.words), None)
        if first is None or first.only_names:  # "@Vezina!" is a name-only sentence
            return False
        words = first.words
        return words[0] == BOT_NAME and not _subject(words, 0)

    def _said(self, clauses: Sequence[Sequence[str]]) -> set[str]:
        """The kinds of phrase a sentence naming the bot says to it."""
        found = [self._said_in(clauses, i) for i in range(len(clauses))]
        kinds = set().union(*found)
        for i, said in enumerate(found):
            for j in (i - 1, i + 1) if said else ():  # "thanks vezina, fuck you"
                if 0 <= j < len(clauses) and BOT_NAME not in clauses[j]:
                    kinds |= {k for k, phrases in self.lists if phrases.alone(clauses[j])}
        return kinds

    def _said_in(self, clauses: Sequence[Sequence[str]], i: int) -> set[str]:
        """The kinds clause `i` says to the bot; one that is only its name
        pairs with the clauses around it ("Vezina, thanks", "thanks for the
        stats, Vezina")."""
        words = clauses[i]
        if BOT_NAME not in words:
            return set()
        if _vocative(words):
            before = clauses[i - 1] if i > 0 else ()
            after = clauses[i + 1] if i + 1 < len(clauses) else ()
            return {
                k
                for k, phrases in self.lists
                if phrases.before(before) or phrases.leads(before) or phrases.after(after)
            }
        if all(w == BOT_NAME or _FILLER.fullmatch(w) for w in words):
            return set()  # only the name, joined to another ("and Vezina too")
        return {k for k, phrases in self.lists if phrases.named(words)}
