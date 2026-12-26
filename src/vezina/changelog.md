<!--
Vezina's change log, shown to moderators by /change-log (vezina.changelog).
Plain language for members and moderators, not programmers.

- One "## <version>" section per release, newest first; the version is the
  heading's first word.
- "### Announcement" in a section is the short member-facing version
  (/change-log announcement:True), ready to paste into #announcements.
- The baseline marker below names the last tagged release: /change-log shows
  every section above it. On tagging a release, point it at that version.
-->
<!-- baseline: 1.1 -->

# Vezina change log

## 1.2 (release candidate, date to be decided)

### New for everyone
- Bet your stocks game points on NHL games: moneyline, puck line or total. One pick is a single; two or more (one per game) make a parlay that pays all its odds multiplied. Overtime and shootouts count (the shootout winner gets the extra goal, as at a real sportsbook).
- `/parlay odds` shows the next games' odds; `/parlay place` takes a stake and your picks, chosen from a list, and you confirm before anything is bet. If the odds move, you're asked again.
- `/parlay open`, `/parlay history` (your record: wins, losses, pushes, profit, best hit) and `/parlay leaderboard`.
- `/balance`: your cash, shares, open bets and net worth in one place. Open bets count at their stake on the stocks leaderboard.
- Add `public: True` to share an answer or your bet slip in the channel (no pings). `/stocks portfolio` has it too.
- Bets settle by themselves when games end. A public slip updates in the channel with ✅/❌/➖ for each pick; a private bet's result comes by DM.
- Swear jar: the bot now counts everyone's swearing, word by word, in messages that stay up. Mild words like "damn" and "wtf" count too.
- New opt-in channel #swear-jar: one line each time someone swears, with who, where, when and their running total. It never shows the word, and a private or age-restricted channel shows as "a private channel". Use `/swearjar join` to see it and `/swearjar leave` to hide it; you're counted either way.
- `/swearjar leaders` shows the top 10 swearers to the whole channel, without pinging anyone. Add a word to rank one word; it also covers that word's longer forms ("fuck" includes fucking, fucker…). The `/swearjar` commands have no wait between uses.
- Getting in is quicker: onboarding no longer asks your age or your gender. Press **Get started** in #welcome and you're in. To join Women in Hockey, ask the moderators to set your gender with `/gender-request`.
- A new #planes channel in Other Sports, for planes and aviation.
- Vezina notices when you thank it: "thanks Vezina", "good bot, Vezina", or just "thanks" in reply to one of its messages gets a ❤️. Insult it and you get a 😢. Talking about the Vezina Trophy ("the Vezina", "Vezina voting", "won the Vezina") and thanking anyone else don't count.

### Safety & moderation
- If the bot restarted in the middle of letting someone out of exile, they could be stuck with the Exiled role. They're now let out at the next start or `/setup`, with a note in #mod-log, and `/exile remove` works on them too.
- Role changes made by the bot (restoring roles when someone rejoins, sending members to onboarding, `/fix-roles`, exiling) no longer undo a role a moderator or another bot gave at the same moment.
- The swear jar counts with exactly the same word list as the "too much swearing" check, so `/wordlist remove` takes a word out of both. Messages that moderation removes, and edits, are never counted; staff, archived and exile channels aren't counted. If a counted message is deleted later, by anyone (or its thread is), its swears come off the count.
- Bets close at puck drop. Postponed or cancelled games drop out of a bet, and if every pick drops out the stake comes back.
- While you have a bet open, you aren't topped back up to 100 points.

### For moderators
- `/teamgif set` and `/teamgif reset` share one short wait, spent only when the command goes through: a refused attempt (wrong channel, bad link, file too big, GIF already the default) doesn't make you wait. Server moderators don't wait at all, so resetting several GIFs in a row works.
- Use `/exile add` rather than giving the Exiled role by hand: at startup and on `/setup` the bot lets out anyone holding Exiled who isn't on the exile list, with a note in #mod-log.
- When the bot has to drop an old link check because a member has too many waiting, #mod-log now always lists the messages that were never checked, not just the bot's own log.
- New self-service role "Swear Jar" (`[roles] swear_jar`). `/setup` creates it and #swear-jar, warns if the role grants a dangerous permission, and onboarding takes it away from members who haven't finished.
- `/cutover swears` counts the swear jar from earlier messages too: every channel and thread the bot can read, with the same rules, in the background. Nothing is posted to #swear-jar, a message is never counted twice (so it's safe to run again), and when it's done you get the totals and any channels it couldn't read, with a line in #mod-log.
- `/parlay void id reason [leg]` refunds a bet or drops one pick, with a #mod-log line; the owner is told.
- `/parlay status` shows where odds come from, their last and next update, and this month's credits.
- New members are no longer asked whether they're under 18 or a woman. They count as adults with gender "Not specified" until a moderator says otherwise: give the minor role (Junior) by hand to someone under 18 (the bot remembers it, also if they leave and rejoin), and approve a `/gender-request` to change someone's gender (Female opens Women in Hockey). Answers members already gave are kept.
- For test servers: with `[bot] debug = true` in config.toml, `/debug wipe-user` deletes everything the bot stores about someone and sends them back to the start of onboarding, so you can try it as a new member. It lists what it cleared and logs to #mod-log. Off by default, and then the command doesn't exist at all.
- When someone thanks or insults Vezina, #mod-log shows their message with the 5 messages before it and a link to it, at most once per member every 10 minutes (the reaction is still added). The phrases are in `datasets/praise.txt` and `datasets/insults.txt`; the emojis, other names for the bot, the wait and the number of messages are settings under `[praise]`, which can also turn it off.

### Behind the scenes
- Swear counts are stored per message, member and word, and are deleted with a departed member's other data after `[privacy] retain_departed_days`. Members who left aren't shown on the boards.
- Removed an old, unused table left over from the first server cutover.
- Team-moderator polls no longer carry support for the old emoji-reaction votes; every poll uses the Approve/Reject buttons.
- The unused `[games] placeholder_gif` setting is gone: every game event with a GIF has its own built-in one. An older config.toml that still sets it starts fine and logs a warning.
- Tidied away bits of code that only the tests used, and shared helpers that were written several times over.
- Odds come from the NHL's own free betting-partner feed (DraftKings), with The Odds API as an option or backup (`ODDS_API_KEY`), kept within a monthly budget: fetched only on game days, a few times before puck drop. They're cached in a separate `var/odds.sqlite3` that doesn't need backing up.
- A departed member's bets are deleted with the rest of their stocks game data.

### Announcement
**Vezina 1.2 is here!**
- 🎲 Betting is here: put your stocks points on tonight's games with `/parlay odds` and `/parlay place`. Make one pick for a single or chain several into a parlay; bets settle on their own at the final horn, shootouts included.
- 💰 Check your whole wallet with `/balance`, and see who's up most with `/parlay leaderboard`.
- 🤬 New: the Swear Jar! Every swear now counts. Use `/swearjar join` to watch #swear-jar fill up (it never shows the word), and `/swearjar leaders` to see who has the potty mouth, overall or for any word.
- 🎞️ Team moderators: a refused `/teamgif` command no longer makes you wait a minute before trying again.
- ✈️ New #planes channel in Other Sports for all things aviation.

## 1.1 (2026-12-24)

### New for everyone
- Upcoming NHL games now appear as Discord events, with the matchup, arena and TV channels.
- `/schedule` links each game to its Discord event.
- Every channel has a short description, and channels with commands have a pinned guide to them.
- Busy commands like `/schedule`, `/contract` and `/ticker` now have a short wait between uses, so nobody can flood them.
- Stocks: a team can't be traded from puck drop until its result counts (intermissions included). While the lowest-priced team plays, nobody trades, since its result moves every price.
- A new Other Sports section with #football, #soccer and #f1; #other-sports moves there for everything else.
- #boarding: reactions from brand-new accounts or members who just joined don't count, and posts by bots and webhooks are never boarded.
- Stocks: preseason and playoff games no longer close trading; trading pauses while the standings are out of date.

### Safety & moderation
- Links are now checked for scams and viruses: a dangerous one is removed as soon as it's found, and the poster is muted until a moderator takes a look.
- Someone muted for a bad link gets a friendly private message: it's a safety step, not a punishment, with tips in case their account was hacked.
- Disguised links and look-alike letters from other alphabets no longer slip past the link checks or the word filter.
- Fake Discord links (like discord.gg.something.cc or dlscord.com) are removed and the poster is muted until a moderator looks.
- Exiled members are fully locked out: they can't use any button or command except `/feedback`, and lose any team moderator role.
- A minor role a moderator adds by hand is now remembered, so leaving and rejoining doesn't drop it.
- New members always stay behind the welcome questions, even if they joined while the bot was offline or busy.
- Only moderators and admins can create server events; an event anyone else (or another bot) creates is removed.
- Replies from apps that members installed themselves are checked as if the member wrote them.
- Poll text, thread titles and nicknames are checked by the word and link filters too.
- An exiled member who is given a role back has it taken away again at once.
- A scam link hidden inside another link (like a Google redirect) is now found too.
- A team role that carries special powers is never handed out, so picking a team can't give anyone extra control.
- Invisible characters, and bold or spoiler marks inside a word, no longer sneak words or links past the filters.
- A message stuffed with links (more than 20 new ones, or hundreds in all) is removed with a warning: that many can't all be checked.
- Uploaded web pages, PDFs and Office documents are checked for viruses like links are.
- Display names are checked like nicknames: an offensive one is hidden behind "renamed by moderation".
- Real sites that only look a bit like "discord" (such as discogs.com) are no longer mistaken for fake Discord links.
- If someone renames another member's thread to something offensive, the renamer is held responsible, not the thread's owner.
- A dangerous file is removed within seconds, even when it's large.

### For moderators
- `/linkban` keeps a list of banned links: they are removed on sight, and links found to be dangerous are added automatically.
- Links posted by staff are never removed or muted: a dangerous one only gets a quiet report.
- Reports, #mod-log and feedback show links written safely (like `evil[.]com`), so nobody clicks a bad one by accident.
- `/role-order` (admins, also run by `/setup`) puts the roles in a tidy order and takes leftover powers off team roles.
- Moving an old server over (`/cutover run` and `map-role`) is now admin-only and refuses to turn powerful roles into team roles.
- `/change-log` shows these notes.
- One person can now moderate several teams: `/teammod appoint` with another team makes them that team's moderator too, and they keep it when they switch their own team. `/teammod list` marks them as cross-team.
- `/cutover map` and `unmap` are admin-only, and `/cutover run` shows the channel mappings.
- `/fix-roles` can't touch roles at or above your own highest role.
- A link already known to be dangerous is acted on at once, without waiting for a new scan. How old a result may get before a link is scanned again is a setting.
- When someone is quarantined or banned, their other links still waiting to be checked are removed too, with a note in #mod-log.
- Several moderator roles: list them all in the settings (`[roles] moderator_ids`) and each counts as a moderator everywhere; `/setup` no longer takes the Staff channels away from a second moderator role.
- Report buttons answer at once, even when banning someone with many messages.
- A quarantine can't be shortened by a later mute, and isn't put back after a moderator ends it.
- #mod-log shows a reset nickname safely (hidden, links broken) and never puts a slur in a mute's reason.
- Link checks VirusTotal gives up on are noted in #mod-log, as is VirusTotal refusing the bot's key.
- `/wordlist check` lists custom entries switched off for being too slow; adding one again switches it back on.
- `/teamgif set` and `reset` have a short wait between uses.
- `/setup` warns about roles members pick themselves that carry dangerous powers.

### Behind the scenes
- Finished game channels are archived again even when the archive is full of old channels.
- A faulty custom word-filter entry can no longer slow the bot down.
- The bot shuts down cleanly on a restart, so link checks in progress are kept.
- A faster, sturdier database, and a backup script with a daily timer.
- A slow NHL site no longer holds up live goal posts for every game.
- News feeds no longer repost old items, and one failed post doesn't drop the rest.

### Announcement
**Vezina 1.1 is here!**
- 📅 Upcoming NHL games now show up as Discord events, and `/schedule` links to them.
- 📌 Every channel has a short description, and many have a pinned guide to the commands you can use there.
- 🛡️ Links are checked for scams and viruses, and dangerous ones are removed automatically.
- 💬 If a link of yours gets caught, you'll get a friendly message explaining why; a moderator will take a look soon.
- 🏈 A new Other Sports section: #football, #soccer, #f1 and #other-sports.
- ⏱️ A few commands now have a short wait between uses to keep things running smoothly.

## 1.0
The first release: the starting point for these notes.
