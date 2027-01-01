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
<!-- baseline: 1.2.1 -->

# Vezina change log

## 1.2.2 (2026-12-31)

### New for everyone
- `/score` now shows the game as a picture, in the same style as the pre-game image: the score between the two logos, the period and shots, every goal with its scorer, assists and the score it made, and the shootout's shooters.
- `!score` posts that picture in the channel as a spoiler: it stays blurred until you click it, so nobody sees the score by accident.
- `!updates` and `!update` now work like `!scoreupdates`: they turn a game's updates by DM on or off, as `/updates` does.
- The end of each period gets a picture too, added to the "End of 2nd" post: the score and shots, that period's goals, when the next period starts, and each team's three forward lines and two defence pairs that played the most together in it. It's added once the NHL has the period's ice time, usually a few minutes in; until then the post is just text.
- The game ends with a game summary picture instead of "End of 3rd": the final score and shots, the three stars with their photos, the goalies, each team's leaders in shots on goal and blocked shots, and the box score, every goal with its assists. When the winner was a real underdog by the pre-game odds, a red "Underdog win" line says so. It's posted once the NHL has published all of it, which can take a while after the final; the game channel stays open until then. If it never all comes in, no summary is posted rather than a half-empty one.
- New, sharper team logos, and every game picture now shows teams by their logos instead of their abbreviations.
- The game pictures end with the server's name and invite link.

### For moderators
- New members no longer skip Discord's rule agreement and phone verification. The bot used to give them a role the moment they joined, and a member with a role skips both. Now it waits: no role until they accept the rules, then Unverified and "Get started" as before (a returning member gets their roles back at that point). Until then they see what everyone can see, read-only. This needs Discord's Rules Screening turned on (Server Settings → Safety Setup) along with the verification level you want.
- `/gamesim` replays a game with the same pictures: the period pictures, and the game summary in place of the end of the 3rd.
- New settings: `SERVER_NAME` and `INVITE_LINK` in `.env` (the name and link on the game pictures), `[games] underdog_max_chance` (how big an underdog the winner must have been for the red line; 0.40, needs betting on) and `[games] summary_max_wait_minutes` (how long the game summary, and the channel's archive, wait for the NHL; 180).

### Announcement
- 📸 `/score` is now a picture of the game: score, shots, every goal and the shootout. `!score` posts it as a spoiler, so click it to see the score.
- 🏒 Every period now ends with a picture of the top lines and pairs, and every game with a summary picture: three stars, goalies, leaders, the box score, and a shout-out when the underdog wins.

## 1.2.1 (2026-12-30)

### New for everyone
- Everyone gets 25 points every day at 9 AM Mountain time, for stocks and bets. It just shows up in your cash: no message.
- Lost points stay lost: there is no more top-up back to 100 when you have no shares and no open bets, so your cash can run down to 0 until the next daily 25.
- `/balance` now comes with a chart of your net worth over the last 14 days, drawn like the team tickers.
- #swear-jar now names channels not everyone can see (for example #penguins-general) instead of saying "a private channel". Only staff channels still say "a private channel".
- The stocks and betting category is now called **The Big Payday**, and it's opt-in: react with 💰 in #role-select to get the Gambling role and see #the-books and #tickers. Remove the reaction to hide them again. The commands (`/stocks`, `/bet`, `/balance`, ...) work for everyone either way.

### For moderators
- `/setup-og` is gone: the OG Blackjack role stays (it still opens the freaks voice channels), give it by hand.
- Rerun `/setup` once: it renames the Stocks category to The Big Payday in place (channels, history and pins kept), limits it to the Gambling role, adds 💰 to the #role-select message and updates the #the-books guide.

### Announcement
- 💰 **The Big Payday**: everyone now gets **25 points every day at 9 AM Mountain time**. In exchange, the automatic top-up back to 100 is gone: lost bets and stock losses now really cost you, down to 0.
- The stocks and betting channels are now opt-in: react with 💰 in #role-select to see #the-books and #tickers.
- `/balance` shows a chart of your net worth over the last 14 days.

## 1.2 (2026-12-29)

### New for everyone
- Bet your stocks game points on NHL games: moneyline, puck line or total. One pick is a game bet (or a player bet, below); picks on two or more games (one per game) make a parlay that pays all its odds multiplied. Overtime and shootouts count (the shootout winner gets the extra goal, as at a real sportsbook).
- `/odds` shows the next games' odds. Bets are placed with `/bet`.
- `/bet` builds a bet without typing: pick a game from a list, then the kind of bet (winner, puck line, total goals, or player bets: a team, then a player), then your pick, each shown with its odds. That's a game bet. Press Add leg to grow it: Add another game makes a parlay, Add player bet puts player bets on the same game to make a same game parlay (below). Take a pick off or start over; the slip always says what kind of bet it is and shows the combined odds. Press Place, type your stake, choose whether to post it to #the-books, and it's placed. If the odds moved or a game started in the meantime, nothing is placed and the slip shows what changed. Only you see the slip, and it closes after 14 minutes.
- `/bets` lists your open bets, `/bet-history` your settled ones and your record (wins, losses, pushes, profit, best hit).
- One `/leaderboard` for the stocks game and betting, since they share the same points: members ranked by net worth (cash, shares and open bets at their stake), each with their betting profit. It replaces the stocks leaderboard.
- `/balance`: your cash, shares, open bets and net worth in one place.
- Add `public: True` to share an answer or your bet slip in the channel (no pings). `/stocks portfolio` has it too.
- Bets settle by themselves when games end. A public slip updates in the channel with ✅/❌/➖ for each pick, and when the bet is decided (won, lost or refunded; a win that would pay back only your stake, say after a void, is refunded) the bot replies to the slip with the result, like "won: 3-leg parlay #12 paid 640 points (+540)" (no pings, once per bet); a private bet's result comes by DM.
- Three Stars: after each day of games, #the-books gets the day's three biggest betting winners, like a game's three stars: who made the most profit on that day's bets, with their best bet (no pings). It's posted once all the day's bets are settled, or by noon Eastern the next day at the latest. A bet counts on the day of its last game. No winners, no post.
- Player props: bet on a player's goals, assists, points, shots, blocked shots, power-play points or saves (over or under), or on him scoring at all, first or last. `/props` shows a game's props (from 8 hours before puck drop); then pick Player bets in `/bet` (one alone is a player bet). A player who doesn't play is refunded, overtime counts and the shootout doesn't, and props are settled once the NHL makes the game's stats official. A parlay still takes one pick per game, props included; a same game parlay (below) combines a game's picks.
- Same game parlays: in `/bet`, after your first pick press Add leg and choose Add player bet to put several bets on one game together, like DraftKings' same game parlays: one game bet (winner, puck line or total) plus player bets, one per player. Bets on one game tend to win or lose together, and no odds source prices them as a combination, so a same game parlay pays a little less than its picks' odds multiplied: 0.85 times as much for each pick after the first (two picks at 2.00 pay 3.40 times the stake instead of 4.00). If a pick is cancelled (say, the player doesn't play) or pushes, it drops out and the rest are re-priced the same way, as DraftKings does (one pick left pays as that pick alone). A winner bet and a total on the same game still can't be combined.
- Swear jar: the bot now counts everyone's swearing, word by word, in messages that stay up. Mild words like "damn" and "wtf" count too.
- New opt-in channel #swear-jar: one line each time someone swears, with who, where, when and their running total. It never shows the word, and a private or age-restricted channel shows as "a private channel". Pick the Swear Jar role with 🤬 in #role-select to see it, and remove your 🤬 to hide it; you're counted either way.
- New #role-select channel: react to pick opt-in roles (as many as you like), remove your reaction to drop one. 🤬 is the Swear Jar; it replaces the old swear jar join and leave commands, which are gone. If you already joined the swear jar, you keep it without reacting. If 🤬 doesn't match what you see, tap it twice.
- `/swearers` shows the top 10 swearers to the whole channel, without pinging anyone. Add a word to rank one word; it also covers that word's longer forms ("fuck" includes fucking, fucker…). It has no wait between uses.
- Getting in is quicker: onboarding no longer asks your age or your gender. Press **Get started** in #welcome and you're in.
- A new #planes channel in Other Sports, for planes and aviation.
- Two more voice channels, freaks-1 and freaks-2, only for members with the OG Blackjack role.
- A tidier channel list. #news-feed is now #news and sits in Information, with #team-select and #role-select: same channels, same messages, and you still join or leave #news with `/newsfeed`. The Roles, News and Special Zones categories are gone.
- #help is gone: for help, use `/feedback` to reach the moderators (anonymously), or `/report` to report someone. The rules now say so.
- #women-in-hockey, the politics channels and the text chats beside the voice channels are gone (the voice channels stay). Their messages are kept in the moderators' archive.
- Games get only a text channel now, no voice channel, so the game clock and intermission countdown on the game's voice channel are gone too. The text channel's topic still shows the period, and `/period` there the clock and score.
- A post in #news that mentions a team's role now also shows up in that team's feed channel, and goes from there too when it's deleted.
- Team roles can now be @mentioned, like the moderator role: typing @ and a team's name pings that team's fans.
- Everyone already in the server gets the new OG Blackjack role.
- A private web page for your bet slip (when the server turns it on): `/bet` has an **Open in browser** button that opens your slip on a web page, easier to read and build on a phone or a computer. Your stake is at the top, then one row per pick with its odds and what the bet pays so far, and Add leg adds another. It's the same slip as on Discord, with the same rules: change it on one and the other shows it, and place it from either (a pick Discord can't price for the moment comes off the Discord slip only, not the page's). Afterwards the same page shows your bet and keeps up as its games finish; a bet placed on Discord has a link to its page on the receipt. Keep the link to yourself: anyone who has it can bet with your points. Opening `/bet` again turns your older link off, and a link posted in the server is removed and turned off, and you're told by DM (a placed bet's link turned off this way doesn't come back, but the bet still counts).
- While the bot is starting up, the bet page says "The bot is starting: try again in a moment." and your link keeps working once it's up (it used to say the link no longer works). A slip with more picks than the server now allows can still lose picks on the page; it just can't gain any, or be placed until it's short enough.
- The bet page and `/bet` both say "Post to #the-books". While a bet is being placed on the page, its stake, its #the-books box and a pick being added can't change. A pick whose odds changed between the menu and your slip says "Odds moved from …", and coming back to the page reads the menus' odds again. What the bet pays shows greyed until a new stake is saved, a double click on a pick's × takes off just that pick, and a placed bet's page whose link stops working says so instead of "updates every minute". Screen readers now hear the page's notes, like "Odds changed" and "Settled".
- Vezina notices when you thank it: "thanks Vezina", "good bot, Vezina", or just "thanks" in reply to one of its messages gets a ❤️. Insult it and you get a 😢. Talking about the Vezina Trophy ("the Vezina", "Vezina voting", "won the Vezina") and thanking anyone else don't count.
- `/nextgame` and a team's name shows that team's next game: who they play, home or away, the date and time (Eastern), the arena, where to watch it on TV and a link to its Discord event. It works in any channel.
- `/tv` in a game channel shows where to watch that game: the TV channels in the US, in Canada and elsewhere, national ones first, then each team's local ones, plus the streaming services. `/tv` shows up in every channel's command list (Discord can't hide it), but it only works in game channels; elsewhere it tells you to use it in one.
- `/score` in a game channel shows the score, the clock and every goal so far for both teams, in order: who scored, the assists, when, power-play or short-handed, and the score after it. Only you see it.
- `/updates` in a game channel sends you that game's goals, power plays, periods and final by DM, the same posts the channel gets, until the game ends. Run it again to stop. The bot DMs you first to check it can; if your DMs are closed it tells you, and if you close them later the updates stop. A game can send updates to 100 members (200 across all games), and you can follow 3 games at a time. A goal taken back gets a short "No goal" message; other changes to a post after it went out (late assists) aren't sent. Like `/tv`, both show up in every channel's command list but only work in game channels.
- `!` commands, typed as a plain message (anything after the command is ignored): `!period`, `!score` and `!tv` in a game channel and `!leaderboard` anywhere reply with what their slash command shows, for everyone to see, and `!scoreupdates` turns `/updates` on or off. `!bal` (or `!balance`), `!bets` (or `!placedbets`) and `!bethistory` send you your balance, open bets or betting history by DM, and say so in the channel; if your DMs are closed, it tells you to use `/balance`, `/bets` or `/bet-history` instead. `!bet` replies with a button that opens your own bet slip (whoever presses it gets theirs). `!allin`, `!doubledown` and `!rbet` reply "Deprecated command, please use /bet", and `!retractbet` that bets can't be taken back once placed. `!report` and `!nextgame` point you to `/report` and `/nextgame` (`!report` also says to delete your message). One `!` command every 15 seconds each: more are ignored. When several people type the same one in a channel within 10 seconds (say `!score` right after a goal), one answer goes out and the rest are ignored. The betting ones only work while betting is on.

### Safety & moderation
- If the bot restarted in the middle of letting someone out of exile, they could be stuck with the Exiled role. They're now let out at the next start or `/setup`, with a note in #mod-log.
- Role changes made by the bot (restoring roles when someone rejoins, sending members to onboarding, exiling) no longer undo a role a moderator or another bot gave at the same moment.
- The swear jar counts with exactly the same word list as the "too much swearing" check, so `/wordlist remove` takes a word out of both. Messages that moderation removes, and edits, are never counted; staff, archived and exile channels aren't counted. If a counted message is deleted later, by anyone (or its thread is), its swears come off the count.
- Bets close at puck drop. Postponed or cancelled games drop out of a bet, and if every pick drops out the stake comes back.
- While you have a bet open, you aren't topped back up to 100 points.
- A brand-new account that puts a link in the title of someone else's thread is now reported, like one that posts a link.
- `/report` and a member, with an optional message, reports them to the moderators from any channel. #mod-reports shows who reported whom, the channel with a link to its latest message, and your message (its links can't be clicked); it pings no one, and only you see the "sent" reply. You can't report yourself or the bot, and you can send 3 reports every 10 minutes.
- An exiled member no longer gets `/updates` DMs.
- Links with `_` in them (like `example.com/a_b`) are now checked whole: they used to be cut at the `_`, so a link check could look at a shorter link.

### For moderators
- `/teamgif set` and `/teamgif reset` share one short wait, spent only when the command goes through: a refused attempt (wrong channel, bad link, file too big, GIF already the default) doesn't make you wait. Server moderators don't wait at all, so resetting several GIFs in a row works.
- Use `/exile add` rather than giving the Exiled role by hand: at startup and on `/setup` the bot lets out anyone holding Exiled who isn't on the exile list, with a note in #mod-log.
- When the bot has to drop an old link check because a member has too many waiting, #mod-log now always lists the messages that were never checked, not just the bot's own log.
- New self-service role "Swear Jar" (`[roles] swear_jar`). `/setup` creates it and #swear-jar, warns if the role grants a dangerous permission, and onboarding takes it away from members who haven't finished.
- New #role-select channel in Information: `/setup` posts its message and puts back its text and reactions. Only members who finished onboarding and aren't exiled get a role there, and picking more than 5 times a minute is refused. A role that grants any permission is never handed out there: the reaction is taken back, with a warning in #mod-log.
- `/cutover swears` (with `[bot] setup = true`, see below) counts the swear jar from earlier messages too: every channel and thread the bot can read, with the same rules, in the background. Nothing is posted to #swear-jar, a message is never counted twice (so it's safe to run again), and when it's done you get the totals and any channels it couldn't read, with a line in #mod-log.
- `/bet-void id reason [leg]` refunds a bet or drops one pick, with a #mod-log line; the owner is told.
- `/bet-status` shows where odds come from, their last and next update, and this month's credits. Both are for moderators only; members don't see them.
- `[parlays] same_game_factor` (0.85) sets how much a same game parlay's odds are trimmed for each pick after the first (above 0, at most 1). A bet keeps the trim it was placed with, so changing it never changes bets already placed.
- Betting is off until you turn it on with `[parlays] enabled = true` in config.toml. While it's off there are no betting commands (`/bet`, `/bets`, `/odds`, `/props`, `/bet-history`, `/bet-void`, `/bet-status`) and no `/balance`, no odds are fetched, `/leaderboard` shows net worth alone, and the #the-books topic and guide don't mention betting (`/setup` updates them). Bets placed while it was on wait untouched, and settle (or are refunded, if their game never finished in time) once it's back on; until then their stakes stay held (no `/bet-void`, no top-up to 100), so turn it off for good only once no bet is open.
- Player props need The Odds API (`ODDS_API_KEY`) and cost credits: they're fetched one game at a time, only when someone asks, and never more than `[odds] props_credits_per_day` or the month's credits left (spread over its days) allow, keeping the reserve. `/bet-status` shows what they spent. The free plan covers about two games a day; for every night, the $30 plan (see the README). Without them, the #the-books guide doesn't mention props.
- Odds refreshed from The Odds API because someone asked (a bet, `/odds` or the bet page on stale odds, mostly mornings before the NHL lists the day's games) spend at most `[odds] on_demand_credits_per_day` credits a day (6: two refreshes; 0 = only on schedule).
- New members are no longer asked whether they're under 18 or a woman. They count as adults with gender "Not specified" until a moderator says otherwise: give the minor role (Junior) by hand to someone under 18 (the bot remembers it, also if they leave and rejoin), and a gender role by hand to change someone's gender (see below). Answers members already gave are kept.
- Fewer commands, so the list is shorter. What to do instead:
- Letting someone out of exile: take the Exiled role off them. They leave the exile list and get their roles back, with a line in #mod-log. If you do it while the bot is offline, it lets them out when it starts, as long as the audit log shows you did it; otherwise it puts Exiled back, with a line in #mod-log, and you take it off again. Someone listed in `[exile] user_ids` in config.toml gets the role straight back, and #mod-log says to take their ID out of the config instead. `/exile remove` is gone; `/exile add` and `/exile list` stay. Someone `/exile add`ed who isn't in the server stays on the list until they join (they land in #exile): take Exiled off them then.
- Buttons on old gender requests in #mod-approvals now just say requests are gone and disappear.
- Gender: give someone the Male, Female or Unspecified role by hand. The bot remembers it (also when they leave and rejoin, and when you do it while the bot is offline) and takes their other gender role off. `/gender-request` is gone, and with it the gender requests in #mod-approvals.
- Women in Hockey: #women-in-hockey is gone, and with it the bot's Women in Hockey role: `/setup` no longer makes it and the bot no longer handles it. The role stays in the server until you delete it (Server Settings → Roles). `/women-in-hockey` is gone. An older config.toml that still sets `[roles] women_in_hockey` starts fine and logs a warning.
- Archiving a channel: drag it into the Archive category and sync its permissions (moderators only). `/archive` is gone.
- Role order: `/setup` puts the roles in order as its last step and says what it did in its report. `/role-order` is gone.
- Standings: `/refresh standings` (or just `/refresh`) redraws them. `/standings refresh` is gone.
- Prices: #tickers shows every team's chart, and `/stocks chart` one team's. `/stocks prices` and `/ticker` are gone.
- `/game open` is gone: game channels open by themselves before puck drop.
- `/fix-roles` is gone: `/setup` still takes over the server's own team roles named like a team ("TOR", "Maple Leafs"); move members off any other old role by hand.
- `/linkban` is now `/links`, with the same `add`, `remove` and `list`.
- `/swearjar leaders` is now `/swearers`, with the same optional word.
- `/gamesim` only exists with `[bot] debug = true`. `/cutover` only exists with the new `[bot] setup = true` in config.toml: turn it on for moving a server onto Vezina or counting old swears, then off again (restart the bot after changing it). `/setup` keeps hiding the old channels either way.
- For test servers: with `[bot] debug = true` in config.toml, `/debug wipe-user` deletes everything the bot stores about someone and sends them back to the start of onboarding, so you can try it as a new member. It lists what it cleared and logs to #mod-log. Off by default, and then the command doesn't exist at all.
- When someone thanks or insults Vezina, #mod-log shows their message with the 5 messages before it and a link to it, at most once per member every 10 minutes (the reaction is still added). The phrases are in `datasets/praise.txt` and `datasets/insults.txt`; the emojis, other names for the bot, the wait and the number of messages are settings under `[praise]`, which can also turn it off.
- A link containing a backtick no longer breaks the layout of a report.
- The bet page is off until you turn it on with `[web] enabled = true` in config.toml. It needs betting on, the web address members reach it at (`[web] public_url`) and a reverse proxy with HTTPS in front; keep that proxy's access log off, since a page's address is its secret. The README's "Bet page" explains the setup. A bet link posted in the server is removed quietly: it doesn't show in #mod-log. Reports, #mod-log and the bot's logs show `hidden-bet-link` in place of a bet link's secret part, and a link stops working as soon as it is posted, even in a message moderation removes. VirusTotal is never asked about a bet page link. Turning the page off turns every bet link off the next time the bot starts. `[web] public_url` must be a whole web address with no path after it (like `https://bets.example.com`, not `https://example.com/bets`): the bot refuses to start otherwise. The proxy's error log records a page's address each time it can't reach the bot, so keep that from logging it too, and give the proxy a rate limit (the README says how).
- When the bot gives up on a member's link checks, #mod-log names the limit they were over: the day's or the hour's (it always said the hour's).
- Run `/setup` once to create the new freaks-1 and freaks-2 voice channels and the OG Blackjack role if it's missing. Only members with that role (and moderators) can see and join those two channels; exiled members can't.
- Run `/setup` once to tidy the channels (it's safe to run again: it only does what's left). It renames #news-feed to #news and moves it into Information (same channel: its messages, pins, guide, feeds and who can see it stay; only moderators and the bot post there), moves #team-select and #role-select into Information, and moves #help, #women-in-hockey, #us-politics, #ca-politics and each voice channel's text chat (like #gaming-1-text) into Archive, moderators only. Those are kept there for good: they're never cleaned out after `[archive] retain_days` like old game channels; delete them yourself when you no longer want them. Then it deletes the Roles, News and Special Zones categories, but only once they're empty: if one still holds a channel (say, a politics channel with another name), the `/setup` reply names it; move that channel elsewhere or into Archive and run `/setup` again. Until `/setup` renames it, the bot keeps using #news-feed under its old name.
- Run `/post rules` to add the new line about `/feedback` and `/report` to #rules.
- Games no longer open a voice channel. A game voice channel still there from before is deleted when the bot starts (or when its game is archived); the game's text channel stays. The bot's invite link no longer asks for Set Voice Channel Status, which only the game clock used.
- A #news post that mentions a team's role is forwarded to that team's feed channel, once per team. Only a real role mention counts, not the team's name typed as text ("@Maple Leafs"); webhook and other bots' posts likewise. The bot's own posts are never forwarded, and editing a post doesn't forward it again. To mention a team's role, pick it from Discord's @ list: team roles are now mentionable (`/setup` turns that on for existing ones). Deleting the post also deletes its forwards (for posts up to 30 days old). In #news the link fixer always answers with a reply and never replaces the post, so every team still gets it.
- The #moderators command reference lists `/bet-void` and `/bet-status` while betting is on.
- New, temporary: `/setup-og` (administrators) creates the OG Blackjack role if it's missing (no permissions) and gives it to everyone in the server now, skipping bots, members who already have it and exiled members. It shows its progress, then a summary, with a line in #mod-log; running it again only fills in who's missing. If the role is deleted while it runs, it stops and says so. It will be removed in a later version.
- The stocks and betting channel is now #the-books. Run `/setup` once: it renames the existing channel (the one in Stocks, never a same-named channel elsewhere), so its messages and pins stay, and updates its topic and guide in place (the old guide isn't left pinned beside a new one). Until then the bot keeps posting bet slips and the Three Stars in it under its old name.

### Behind the scenes
- Swear counts are stored per message, member and word, and are deleted with a departed member's other data after `[privacy] retain_departed_days`. Members who left aren't shown on the boards.
- Removed an old, unused table left over from the first server cutover.
- Team-moderator polls no longer carry support for the old emoji-reaction votes; every poll uses the Approve/Reject buttons.
- The unused `[games] placeholder_gif` setting is gone: every game event with a GIF has its own built-in one. An older config.toml that still sets it starts fine and logs a warning.
- Tidied away bits of code that only the tests used, and shared helpers that were written several times over.
- Odds come from the NHL's own free betting-partner feed (DraftKings), with The Odds API as an option or backup (`ODDS_API_KEY`), kept within a monthly budget: fetched only on game days, a few times before puck drop. They're cached in a separate `var/odds.sqlite3` that doesn't need backing up.
- Player props are cached beside the odds, the players matched to the NHL's rosters by name (a name two players share isn't offered), and graded from the NHL's boxscore. Bets placed before this keep every pick as it was.
- A departed member's bets are deleted with the rest of their stocks game data.
- A same game parlay is stored with the trim and the payout cap it was placed with; bets placed before stay as they were.
- Gender requests are no longer stored: the old ones are deleted when the bot starts.
- When a command fails, only you see the "something went wrong" message, also for commands that answer in the channel.
- A game's summary is posted even when the NHL's data for one of its goalies is incomplete.
- If an already-posted goal can't be updated, the game's later posts no longer wait for it.
- The bot remembers which feed-channel forwards came from each #news post (message numbers only) for 30 days, to delete them with the post.
- Who asked for `/updates` on which game is stored until the game ends (and survives a restart); it's deleted with a departed member's other data.
- Bet page links are stored only as a fingerprint, never the link itself, and the bot's logs never show one, not even in the web server's error for a malformed request. Links that stopped working are deleted every hour, and a departed member's go with the rest of their data.

### Announcement
**Vezina 1.2 is here!**
- 🎲 Betting is here: put your stocks points on tonight's games. `/bet` lets you pick games and bets from menus (`/odds` shows the odds). One pick is a game bet; add other games for a parlay. Bets settle on their own at the final horn, shootouts included.
- 💰 Check your whole wallet with `/balance` and your bets with `/bets`, and see who's up most with `/leaderboard`: one board for stocks and bets.
- 🏒 Player props: will your favourite score tonight? `/props` shows a game's player bets (goals, points, shots, saves...).
- 🎯 Same game parlays: in `/bet`, Add player bet adds player bets on the same game: a pick on the winner plus player bets (one per player).
- ⭐ Three Stars: after each night of games, #the-books names the day's three biggest betting winners.
- 📚 The stocks and betting channel is now #the-books: same channel, same messages.
- 🌐 Bet in your browser: `/bet`'s **Open in browser** button opens your slip on a private web page. Keep that link to yourself.
- 🤬 New: the Swear Jar! Every swear now counts. React with 🤬 in #role-select to watch #swear-jar fill up (it never shows the word), and `/swearers` to see who has the potty mouth, overall or for any word.
- 🎞️ Team moderators: a refused `/teamgif` command no longer makes you wait a minute before trying again.
- ✈️ New #planes channel in Other Sports for all things aviation.
- 🎙️ Two new voice channels, freaks-1 and freaks-2, for OG Blackjack members.
- 🧹 Tidier channels: #news-feed is now #news, in Information next to #team-select and #role-select. #help, #women-in-hockey and the voice channels' text chats are gone. Need help? `/feedback` reaches the moderators anonymously, and `/report` reports someone.
- 🏒 Game channels are text only now: games no longer get a voice channel.
- 📰 #news posts that mention your team's role now show up in your team's feed channel too.
- 🃏 Everyone already here gets the new OG Blackjack role.
- 📺 `/tv` in a game channel shows where to watch the game, and `/nextgame` shows any team's next game, where to watch it and its event.
- 🚨 In a game channel, `/score` shows every goal so far, and `/updates` sends you the game's goals and the final by DM.
- 📣 Someone breaking the rules? `/report` them from any channel: only the moderators see it.
- ❗ Rather type? `!period`, `!score`, `!tv`, `!leaderboard`, `!bal`, `!bets` and `!bet` work as plain messages too. Your balance and bets come by DM.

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
