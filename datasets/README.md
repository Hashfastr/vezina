# Moderation datasets

Word and domain lists read by the moderation detectors
(`vezina.moderation.wordlists`), and the phrase lists of passive praise
(`praise.txt`, `insults.txt`, see below). `[moderation] datasets_dir` points
the bot at another directory. Edits to the shipped files apply on restart;
`/wordlist` changes apply at once.

## Policy: PG-13

The server is rated like an MPA PG-13 film. Swearing up to "fuck" (as an
expletive) is fine. Slurs, sexually explicit language and anything harsher
than "fuck" (e.g. "cunt") get a message removed. A wall of swearing in one
message is removed too. When a word also has an everyday or hockey meaning
("puck", "deke", "biscuit", "wood", "balls", "rimming", "dogging", "pasty",
"niggling"), it stays off the lists: a wrong hit deletes a fan's message.
Anatomy and clinical words, mild innuendo, and words needed to discuss the
news (crimes, history) are allowed.

## Files

| File | A match means | Detector |
|---|---|---|
| `severe.txt` | Mute, delete, @Moderators (HIGH). Only the f-slur and the hard-R n-word. | `severe_word` |
| `slurs.txt` | Removed + warning, quiet report (WARN). Racial, ethnic, religious, homophobic, transphobic, ableist slurs. | `pg13_word` |
| `nsfw.txt` | Removed + warning (WARN). Sexually explicit terms and language harsher than "fuck". | `pg13_word` |
| `profanity.txt` | Nothing on its own. A message with `[moderation] excess_cussing` (4) or more occurrences (repeats count) is removed + warning (WARN). | `excess_cussing` |
| `report.txt` | Quiet report, the message stays (LOW). Threats, self-harm baiting, fighting talk. | `report_word` |
| `phishing_domains.txt` | A clickable link to these domains (or subdomains): quarantine (SECURITY: muted until a moderator acts). Only quoted (in code, defanged) or named without `https://`: mute, delete (HIGH). | `phishing_domain` |
| `piracy_domains.txt` | Links to these domains: removed + warning (WARN). | `piracy_link` |
| `custom.txt` | Local changes, see below. Git-ignored. | `pg13_word` |
| `praise.txt` | Not moderation: thanks aimed at Vezina get a ❤️ (`[praise] praise_emoji`) and a #mod-log entry with the messages before them. See below. | `vezina.praise` |
| `insults.txt` | Not moderation: insults aimed at Vezina get a 😢 (`[praise] insult_emoji`) and the same entry; they beat praise. | `vezina.praise` |

Banned links are not a dataset: moderators manage them with `/linkban`
(stored in the database, `vezina.moderation.linkbans`), and VirusTotal adds
the links it flags.

Each word list holds one term per line; `#` starts a comment, blank lines
are ignored. A plain term is matched as a whole word (plus "s", "es" or "z")
after normalizing: case, accents, look-alike letters, leetspeak (`sh1t`),
spacing (`s h i t`) and repeated letters (`shiiit`). A single letter in a
term matches any repetition; a doubled one needs at least two ("nigger"
never matches "Niger"). Other word forms ("fucking") need their own line. A
line starting with `re:` is a Python regex over the normalized text (lower
case, words separated by single spaces), for exceptions such as
`re:\bchinks?\b(?! in (?:the|his|her|its|their|our|your|my) armou?r)`.

## custom.txt and /wordlist

Server moderators manage `custom.txt` with `/wordlist` (replies only they
see; #mod-log notes the change without the word, the JSON journal has it):

- `/wordlist add <word>` writes `word`: messages with it are removed with a
  warning. If an earlier remove switched the word off, the `-word` line is
  deleted instead. Words a removing list already catches aren't added.
- `/wordlist remove <word>` deletes a custom word's line, and for a word in
  a shipped list writes `-word`, which switches it off in every list
  (severe, slurs, nsfw, report, profanity).
- `/wordlist check <text>` shows which lists and terms match the text.

The file can also be edited by hand (one `term` or `-term` per line, then
restart the bot).

## praise.txt and insults.txt

Passive praise (`cogs.praise`, `[praise]` in config.toml): a message that
thanks Vezina gets a ❤️, one that insults it a 😢, and #mod-log the messages
before it. Both files use the format above (plain terms and `re:` lines,
normalized the same way) and are read per sentence (a line break or `.` `!`
`?` `;` ends one) and per clause (a comma, colon or dash ends one). Only the
member's own words count: quoted lines (`> `), quotes (`"…"`, `“…”`) and code
are left out. In a sentence the bot's names ("Vezina", `[praise] aliases`,
its server nickname, its or its role's @mention) are written `vezina`, the
word the lists use for the bot.

- A line with `vezina` matches anywhere in a clause: `vezina sucks` also
  catches "honestly Vezina sucks lol".
- A line without it is a bare phrase (`thanks`, `good bot`, `fuck off`). It
  counts
  - right before or after the bot's name, small words between aside ("thanks
    vezina", "Vezina lol thanks"; "Vezina, thanks" and "thanks, Vezina"
    too, a clause that is only the name pairing with the clauses around it);
    not when the name is talked about: the subject of a verb after it
    ("thanks, Vezina is down", "ty Vezina posted it"), after "about", "for",
    "and", "ask" and the like ("shut up about Vezina, thanks", "Hellebuyck for
    Vezina, thank you"), or in another clause;
  - at the start of a clause ending with the name, when nothing or a
    complement ("for", "on", "tonight"…) follows it: "thanks for the stats,
    Vezina"; not "thank you Helly, Vezina" (aimed at Helly) or "thanks, I'll
    ask Vezina";
  - as a whole sentence in a reply to one of the bot's own messages (not in
    #feedback, #mod-reports or #mod-log, where its posts carry members'
    words), in a message that opens with its @mention ("@Vezina can you post
    the lineup? ty") or in one with a sentence that is only its name
    ("Vezina! Thank you!"; not the echo question "Vezina? Thanks").

  Small words at either end of a phrase don't count ("lol thanks", "thanks
  man"). Keep bare phrases about the one spoken to: a reply "nice" or "lol"
  is about what the bot posted.
- A `re:` line is matched as written over the clauses naming the bot: put
  `vezina` in it, e.g. `re:(?<!\bholy )\bf+u+c+k+ vezina\b`.
- The Vezina Trophy is not the bot: a name right after "the", "a", "his",
  "your", a possessive, a number or "won", right before "trophy", "voting",
  "race", "winner", "calibre", "'s", "debates" and the like, a plural
  ("Vezinas"), or any name in a message about awards ("Hart", "finalists",
  "voters") reads as "trophy" (word lists in `vezina.praise.detector`).
  When a message could be either, it is left alone: a missed heart is
  harmless, a heart on trophy talk is noise.
- When both lists match a message, the insult wins ("thanks for nothing,
  Vezina", "thanks Vezina, for nothing").

`/wordlist` doesn't touch these lists; edit them and restart the bot.
