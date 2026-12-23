# Moderation datasets

Word and domain lists read by the moderation detectors
(`vezina.moderation.wordlists`). `[moderation] datasets_dir` points the bot
at another directory. Edits to the shipped files apply on restart;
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
