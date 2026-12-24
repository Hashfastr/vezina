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
<!-- baseline: 1.0 -->

# Vezina change log

## 1.1 (release candidate, date to be decided)

### New for everyone
- Upcoming NHL games now appear as Discord events, with the matchup, arena and TV channels.
- `/schedule` links each game to its Discord event.
- Every channel has a short description, and channels with commands have a pinned guide to them.
- Busy commands like `/schedule`, `/contract` and `/ticker` now have a short wait between uses, so nobody can flood them.
- Stocks: a team can't be traded from puck drop until its result counts (intermissions included). While the lowest-priced team plays, nobody trades, since its result moves every price.
- A new Other Sports section with #football, #soccer and #f1; #other-sports moves there for everything else.
- #boarding: reactions from brand-new accounts or members who just joined don't count, and posts by bots and webhooks are never boarded.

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

### Behind the scenes
- Finished game channels are archived again even when the archive is full of old channels.
- A faulty custom word-filter entry can no longer slow the bot down.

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
