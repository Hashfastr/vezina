# Vezina

A Discord bot for an NHL fan community, named after Georges Vézina. It builds and
maintains the server layout, ties members to their NHL team, runs live per-game
channels from the public NHL API, and gives moderators light-touch tooling.

## Features

| Area | What it does | Commands |
|---|---|---|
| Layout | Creates/repairs every category, channel, role and permission from `layout/spec.py`. Never deletes a role or channel. A renamed channel (`names.FORMER_NAMES`) is renamed in place, keeping its history and pins, also when it moved category (`#news-feed` in News → `#news` in Information); until then the bot finds it under its former name. What the layout dropped goes: a retired text channel still in its old category (`names.RETIRED_CHANNELS`: `#help`, `#us-politics`, `#ca-politics`, `#women-in-hockey`, each voice channel's `-text` chat) is archived to keep (never pruned), and a retired category (`names.RETIRED_CATEGORIES`: Roles, News, Special Zones) is deleted once nothing is left in it; one still holding a channel is kept and named in the `/setup` reply, for you to move or archive that channel by hand. | `/setup` (admin) |
| Archive | A finished game's channel goes to a mods-only Archive, pruned after `[archive] retain_days`. To archive a channel by hand, drag it into the Archive category and sync its permissions (mods only; not pruned). A channel `/setup` retires from the layout is archived the same way, also never pruned. | — |
| Teams | 32 logo emojis; react on the two `#team-select` messages to pick one team, unlocking its category. | — |
| Opt-in roles | `#role-select` (Information, read-only, reactions allowed) holds one bot message listing the opt-in roles, any number of which a member may hold: react with a role's emoji to get it, remove the reaction to drop it. Two: 🤬 for `[roles] swear_jar` ("Swear Jar", sees `#swear-jar`) and 💰 for `[roles] gambling` ("Gambling", sees `The Big Payday`: `#the-books` and `#tickers`). `/setup` posts the message if missing and repairs its text and reactions (adds missing ones, clears others). Only members who finished onboarding and aren't exiled get a role; any other reaction is taken back, as is a pick past 5 a minute. A role that grants any permission is never handed out (the reaction is taken back, with a `#mod-log` warning) nor taken off by a removed reaction. Members already holding a role keep it without reacting. | — |
| Onboarding | A new member gets no role until they pass Discord's own gates: the server's rules screening (Member.pending) and verification level (a role would exempt them from both, see [First run](#first-run)); Discord then admits them and the bot gives Unverified (or a returning member's roles). Meanwhile they see what `@everyone` may (Discord's preview: read, no posting). New members see only `#welcome` (and read-only `#announcements`, `#rules`) until they press **Get started**. Onboarding asks no questions: new members count as adults with gender Unspecified. A moderator adds the minor role by hand, and changes a member's gender by giving them the Male, Female or Unspecified role by hand: the bot stores it (also when given while it was offline) and takes the other gender roles off, so restores keep it. The bot no longer knows a Women in Hockey role (its channel left the layout in 1.2): delete the role by hand, or keep it as a plain role the bot leaves alone. Answers members gave the age and gender questions of earlier versions are kept. A member who finished onboarding and rejoins gets their minor, gender and team roles back at once. Members already in the server at the first `/setup` skip onboarding: they count as adults, gender Unspecified unless they already hold the Male, Female or Unspecified role (the bot stores that one on every start; a moderator changes it by hand), with the team of the team role they hold (or none: they pick one in `#team-select`). The bot never takes the minor role away, so a moderator may add it by hand to a member who is under 18. | `/newsfeed` |
| Standings | One message in `#standings` with one table image per division, redrawn every `[standings] refresh_minutes` (10). | `/refresh standings` |
| Games | `away-at-home` text channel `[games] open_before_minutes` (30) before puck drop (no voice channel: one left from before 1.2 is deleted at startup), pre-game stats via webhook, the period in the channel topic, period starts, live goals (edited in place when assists arrive) / power plays / periods / result with GIFs (defaults bundled in `src/vezina/games/data/`: `goal.gif`, `powerplay.gif`, `win.gif`; a team's approved GIF replaces them), archived `[games] archive_after_minutes` (30) after the final. Each "End of 2nd" post gets an image in the pre-game image's style, edited in once complete: the score, shots, that period's goals, when the next period starts, and each team's top 3 forward lines and top 2 defence pairs by time together in that period (from the NHL's shift charts, which lag: the image is tried each minute for up to 15 min and only edited in once they cover the whole period, the score then dropped from the post's text; until then, or if they never do, the post stays text). The end of the period that ends the game (the 3rd, or an overtime, with a team ahead) isn't posted: the game summary takes its place. It is an image too, posted once the NHL has published everything it shows (the final state, the three stars and their photos, every goal's scorer, the goalies' decisions, boxscore goals matching the score), under a "Game summary" title: the final score, "CAR WIN · Final" and shots centred across the top; below, the three stars with their photos in circles, the goalies, and each team's top 3 skaters by shots on goal and by blocked shots on the left, and the boxscore (every goal with its assists, each team shown by its logo) on the right, with the server's name (`[bot] server_name`, env `SERVER_NAME`) over its invite link (`[bot] invite_link`, env `INVITE_LINK`), large, at the foot of that column (`games.final_card.LAYOUT = STACKED` puts the boxscore below instead); a shootout's shooters; and, when the closing moneyline gave the winner at most `[games] underdog_max_chance` (0.40) to win (margin removed; needs `[parlays]` odds), a red "UNDERDOG WIN" line across the bottom. It is tried every minute, and the channel isn't archived while it waits; if that data isn't all out within `[games] summary_max_wait_minutes` (180) of the final, no summary is posted at all: never an incomplete one. The pre-game, `/score` and end-of-period images end with the same name and invite link, under a separator line and centred on the image (either left out when not set). In every game image a team is shown by its logo, not its abbreviation (the shots line, goal lists, shootout, lines and pairs, leaders, stars, goalies, the underdog line; the abbreviation only where a team has no logo file). Team logos come from footylogos.com (`scripts/fetch_logos.py`: the SVGs in `data/logos/svg/`, 128 px PNGs for the team emojis, 512 px ones in `data/logos/large/` for the images; team emojis already in the server aren't replaced). Each game starting within `[games] events_days` (14) is also a Discord scheduled event, leaving `events_reserve` (10; under 100) of the server's 100 event slots for its own (`events_enabled = false`: none). In a game channel (only the caller sees the answers; elsewhere they point to the game channels): `/period` shows the clock and score; `/score` the same plus every goal so far, both teams, in order (period and time, scorer, assists, PP/SH, running score) and a shootout's tally, drawn as an image in the pre-game image's style (with alt text; the text if the image can't be drawn; drawn once per change in the game, however many ask); `/updates` turns on (or, run again, off) DMs of that game's new posts (goals, power plays, periods, the final), sent off the live loop, in order, with the post's GIF linked. Turning them on DMs a confirmation first, so closed DMs are refused at once. Subscriptions (`game_updates`) survive restarts and end after the final post (or at the archive), or when the member is exiled; a member whose DMs are closed or who left is dropped at the first refused DM, never retried. Each subscriber's DM channel is opened once and reused. Caps: 100 members per game, 3 games per member, 200 across all games, 100 posts waiting (more are logged and dropped; the queue is in memory; the final post is never dropped, so the subscriptions still end). A goal taken back gets a short "No goal" DM; other edits to posted messages (late assists) aren't DMed. The log gets one line per post DMed, not one per DM. | `/period`, `/score`, `/updates` (game channels) |
| Game sim | Replays a finished game (default: the latest) into the mods-only `#game-sim`: pre-game, every live post with GIFs, summary. No real channels touched; `/gamesim clear` wipes the channel. Registered only with `[bot] debug = true`. | `/gamesim start/stop/clear` (debug) |
| Moderation | Auto-mute + delete + @Moderators for severe slurs, hacked-account bursts, spam (programs, archives, unsafe links and channel-hopping: see Quarantine). Removed with a warning (and a quiet report): slurs and language beyond PG-13 ([datasets/README.md](datasets/README.md)), a pile of swearing in one message (`[moderation] excess_cussing`, default 4), piracy links (`datasets/piracy_domains.txt`: domains, or host/path like `reddit.com/r/piracy`) and vertical spam (`[moderation] vertical_blank_lines` extra blank lines, a single blank between paragraphs not counted, or `vertical_short_lines` lines of 1-5 words; code blocks ignored, and list lines don't count: lineups `Hyman - McDavid - Draisaitl`, `Nurse / Bouchard`, stats `GP: 30`, numbered `1. McDavid`). Quiet reports for milder issues. Scanned: message text, forwarded messages, poll questions and answers; a user-installed app's public reply counts as the message of the member whose app it is (who ran the command, or whose app's message was clicked); when that member isn't known, the clicker is only reported. File names and alt text get the word lists. Thread titles (a new one as the creator's, a rename as the renamer's, from the audit log; renamer unknown: renamed back and reported, no one muted) and the names members show (nickname, else global display name) get the content checks: a flagged one is renamed back, reset or hidden behind the nickname "renamed by moderation" (a worse one also mutes) and reported. A timeout never shortens a longer one (a quarantine). Report clicks are answered at once. Report buttons: unmute / keep / ban (ban: administrators only). | `/wordlist add/remove/check`, `/links add/remove/list` (server mods) |
| Quarantine | Security alerts mute a member until a moderator acts (Discord's 28-day timeout, renewed hourly and on rejoin): posting in `[moderation] hop_channels` (3) channels with `hop_messages` (3) messages within `hop_window_seconds` (10) (game channels and their threads don't count, so a goal posted everywhere at once doesn't trip it; `hop_ignore_game_channels = false` counts them), any program or archive attachment (by name, or by its real type: the bot reads each file's first 64 KiB, so `cat.png` that is a program counts; Office/OpenDocument files only under their own names), or a link whose path ends in one (`.exe`, `.zip`, ...; not `.js`/`.com`/`.app`/`.url`, common in web paths), a link to a known phishing domain (`datasets/phishing_domains.txt`), a link pretending to be Discord (see [Fake Discord links](#fake-discord-links)), or, with a `[virustotal] api_key` (see [VirusTotal](#virustotal-link-checks)), a link VirusTotal flags. A link quarantine's DM is a friendly note: the link was flagged as unsafe, chatting is paused until a moderator looks, what to do if the account was hacked. The messages are deleted, the moderator role is always pinged ("Security alert"), and before deleting, every attached file goes into a ZIP with password `infected` (open it in a sandbox only), posted after the report with each file's SHA-256 and every link defanged (`.` → `[.]`); only files up to the server's upload limit, at most 10 MiB, are downloaded (for at most 10 s, then the messages go); bigger ones are listed by name and size, without a hash. The ZIP is also saved in `evidence/` beside the database. Unmute or Ban on the report (or removing the timeout by hand) ends it; Keep muted keeps it. | — |
| Link fixing | Off unless `[links] enabled = true`. Links members post get embed proxies (x.com → fxtwitter.com or `[links] twitter_proxy`, instagram.com → kkinstagram.com, tiktok.com → tnktok.com, bsky.app → bskx.app) and lose tracking parameters (`utm_*`, `si`, `fbclid`, Amazon `ref` paths, ...). `[links] mode = "repost"` deletes the message and re-sends it fixed through a webhook as the member, marked "(fixed link)", no pings (falls back to reply for replies, thread starters, stickers/polls, big attachments, and always in `#news-feed`, whose posts are forwarded); `"reply"` answers with just the fixed links. Messages moderation deletes are never fixed; ones it only flags (a quiet #mod-reports report) are fixed by reply even in repost mode, so the report still jumps to the original. Moderation deleting an original deletes its fixed copy; edits aren't fixed. | "Delete fixed link" (message menu: the poster or anyone with Manage Messages there) |
| Skrum | Moves up to 5 members' last 5 min of messages from a channel into `#skrum` (webhook as each member, no pings), mutes them in the source channel for N min, pings them in `#skrum`. Messages whose links or files are still being checked on VirusTotal stay behind (the moderator is told how many); in a busy channel the newest 500 are read. Server mods. | `/skrum` |
| Team mods | Fans nominate; the poll closes at midnight (`[teammods] poll_timezone`, Eastern) ending the day after it opens and counts only established fans of that team (see `[teammods]`). Votes are Approve/Reject buttons stored by the bot, so a team mod can't remove votes, and a deleted poll is reposted with its votes intact. Team mods can mute/purge in their category and propose or reset their team's GIFs, which server mods approve with ✅/❌ in `#mod-approvals`; `/teamgif set` and `/teamgif reset` share one per-member cooldown of 60 s, spent only when the command goes through (a refused one doesn't count); server mods have none. A GIF is an uploaded file or a direct link to one (.gif, .mp4, .webp or .png; GIF pages such as klipy.com/gifs/... are refused). The whole file is decoded to check it, and MP4/WebP are converted to GIF so the live posts show them. Limitation: team mods get Discord's own Manage Messages in their category, so they can still delete anyone's message there by hand, server mods' included (only `/team purge` spares server mods); server mods can review deletions in the audit log and `/teammod remove` the mod. Server mods can `/teammod appoint` a fan without a vote. Team roles are one per member, so a team mod is bound to their fan role (dropping it revokes them), except that server mods can `/teammod appoint member team:` for a team whose role the member doesn't hold: such a cross-team mod (marked in `/teammod list`) keeps that team through team-role changes, so one member can moderate several teams. Every team mod is still revoked on leaving the server, exile, or `/teammod remove`. | `/nominate`, `/team`, `/teamgif`, `/gifs`, `/teammod` (server mods) |
| Feeds | RSS/Atom (X via any RSS bridge) into each team's `-feed` channel or the opt-in `#news` (Information); /setup subscribes every team to its NHL.com news. `/feed backfill` posts the last 1-7 days a channel is missing. A channel skips a headline it already showed in the last 48 h, so a story NHL.com publishes twice (on the team's site and league-wide, under different links) posts once. A `#news` post that mentions a team's role (a real role mention; the team's name typed as text, such as `@Maple Leafs`, doesn't count) is forwarded (Discord's Forward) to that team's `-feed` channel, once per team however often it is mentioned. Team roles are mentionable (anyone may @mention one; `/setup` turns it on for existing team roles), so a moderator picks the role from Discord's @ list; only moderators and the bot can post in `#news` (threads included). Webhook and other bots' posts are forwarded the same way, only with a team role of this server mentioned (a followed announcement channel's role mentions are another server's, so its posts usually aren't); the bot's own (its feed posts, its webhooks') never are, a moderator's only once moderation leaves it up. New posts only: an edit isn't forwarded again. Deleting the post (or moderation removing it) deletes its forwards, for posts up to 30 days old. A forward Discord refuses (or a team without a feed channel) is logged and skipped. | `/feed add/remove/list/backfill` |
| Stocks and betting | `The Big Payday` category (formerly `Stocks`; `/setup` renames it in place), seen only by the `Gambling` role (💰 in `#role-select`) and moderators, with `#the-books` and a read-only `#tickers` board (one price chart per team, redrawn on every standings refresh; the first refresh loads the past 2 weeks of prices). A team's price is its points over the league average, shifted so the lowest team is 1 (= points − lowest points + 1), following every standings refresh. Members (after onboarding) start with 100 points, buy and sell shares, and compete on net worth; every member still in the server gets 25 points every day at 9 AM Mountain time (days missed while the bot was offline are paid when it starts again), and nothing else tops cash back up, so it can run down to 0. A team can't be traded from puck drop until the standings count the result (intermissions included); while the lowest-priced team (price 1) plays, no team trades, since its result moves every price. Only regular-season games close trading (the standings never count preseason or playoff games), and while the standings can't be fetched a finished game's teams stay closed rather than reopen at a price without its result. With `[parlays] enabled = true`, members also bet the same points on NHL games (game bets, player bets, parlays): see [Betting](#betting). One `/leaderboard` ranks everyone by net worth (with each member's betting profit while betting is on). | `/stocks buy/sell/portfolio/chart` (chart: just for you), `/leaderboard`, `/odds`, `/props`, `/bet`, `/bets`, `/bet-history`, `/balance` |
| Schedule | Upcoming games, visible only to the caller: in a team's channel (or a thread there) that team's next 5 games, anywhere else every game in the next 2 days. Live games marked, times in each reader's time zone; a game with a Discord event links to it. `/nextgame team` (anywhere; team autocompleted): that team's next game (the one on now, if any) with the opponent, home or away, date and time in Eastern time, the venue when known, where to watch it and its Discord event. `/tv` (game channels): where to watch that game, from the NHL's listings grouped by country (US, Canada, others), national networks first, then each team's local ones, plus the out-of-market streams. Discord can't hide a bot's slash command in some channels only, so `/tv` is listed everywhere and elsewhere just points to the game channels and `/nextgame`. | `/schedule`, `/nextgame`, `/tv` |
| Contracts | An NHL player's contract, posted in the channel: cap hit, term and total, how it ends (UFA/RFA), clauses, a year-by-year table (cap hit, salary, signing bonus, clause) and any signed extension. Names come from every NHL roster (rebuilt daily, kept in the database), so suggestions appear as you type and typed names are matched forgivingly: case, accents, dots (`jt miller`), last name alone (`mcdavid`), initials (`q hughes`), short first names (`zach bolduc`), typos (`quin hughs`). When several players fit (`hughes`), only the caller sees the list. A name on no roster is looked up as typed. Data from [CapWages](https://capwages.com) (its JSON API; PuckPedia and Spotrac block bots), cached for an hour. | `/contract <player>` |
| Cutover | Moves an existing server onto the layout. Map old channels onto new ones to keep their history (old `#general` → `#hockey-general`). Every other old channel is left where it is, as it is, for you to manage by hand; only one whose name the layout uses is renamed in place to `old-<name>` (else `/setup`, which finds channels by name, would take it over). Old categories are kept, renamed to `old-<name>` (even ones the mapping empties), then `/setup` runs. The server's own team roles are kept, members and all: `/setup` renames a role named a team's abbreviation or nickname ("TOR", "Maple Leafs") to the team's full name; `/cutover map-role` names any other ("Leafs"). Rerunnable. `/cutover` is registered only with `[bot] setup = true`: turn it on for the migration (or a swear jar backfill), then off. `/setup` hides old channels from Unverified and Exiled either way. | `/cutover plan/unmap-role/swears` (server mods), `/cutover map/unmap/map-role/run` (admins); `[bot] setup = true` only |
| Mod log | `#mod-log`: one short line per event, batched into plain messages (no embeds, no pings; the last batch is still posted when the bot stops): joins (account age, 🆕 if new), leaves, deleted messages with their text, and from Discord's audit log bans, kicks, timeouts, renames (both nicknames spoilered, links defanged: one may be the slur or masked link the bot just reset), role changes, purges, channel/permission changes, AutoMod, plus team mod, `/skrum`, exile and `/wordlist` actions and thanks or insults aimed at the bot (with the messages before them, see Passive praise). Everything, plus edits (before/after) and bulk deletes, goes to a JSON Lines journal (`[modlog] path`, default `modlog.jsonl` beside the database; `jq`/`grep` it). Needs the bot's View Audit Log. Age/gender roles stay out of both. | — |
| Feedback | Anyone sends an anonymous note to the mods-only `#feedback` (a modal; 5-minute cooldown kept in memory only; the activity log skips it). When auto-moderation mutes or deletes, the member gets a DM saying why (never the matched word) and pointing to `/feedback`. | `/feedback` |
| Member reports | Anyone but an exiled member reports a member from any channel, with an optional message: an embed in `#mod-reports` names who reported whom and the channel, with a jump link to its latest message, and quotes the message defanged, bet link tokens hidden (no pings, no buttons, not stored in the database). Only the reporter sees the reply. Reporting yourself or the bot is refused; 3 reports per member per 10 minutes, in memory only (refused or undelivered ones don't count). The reply waits for the post to `#mod-reports` (the command is acknowledged at once, so a rate-limited channel doesn't make it fail). The moderation journal gets a `member_report` record (no `#mod-log` line); the activity log names the command without who or what. | `/report` |
| Text macros | A member's message whose first word is a `!` macro (any case; the rest is ignored) runs it, answered by a reply that pings no one (`vezina/macros/table.py`, listed in `commands.yml`). `!period`, `!score`, `!tv` and `!leaderboard` answer in the channel what their slash command shows (the first three in game channels; `!score` posts `/score`'s image as a spoiler, blurred until each reader clicks it, or its text inside spoiler bars when the image can't be drawn; elsewhere a pointer to them); `!scoreupdates` (or `!updates`, `!update`) turns `/updates` on or off. With `[parlays] enabled = true` only: `!bal`/`!balance`, `!bets`/`!placedbets` and `!bethistory` DM the member their `/balance`, `/bets` or `/bet-history` (the channel reply says so, or to use the slash command when DMs are closed); `!bet` replies with a button opening the clicker's own `/bet` slip; `!allin`, `!doubledown` and `!rbet` answer "Deprecated command, please use /bet", `!retractbet` that bets can't be retracted. `!report` and `!nextgame` point to `/report` and `/nextgame`. `!report` also says to delete the message. One macro per member every 15 s (more are ignored, in memory); a macro whose answer is the same for everyone (all but the DM ones and `!scoreupdates`) is answered once per channel every 10 s, the rest ignored silently (`!period` also keeps `/period`'s pacing, silently), so a goal's flood of `!score` gets one answer. `!tv` and `/tv` share one NHL request per game a minute. An answer is skipped once the macro's message is gone; messages moderation removes, bots', webhooks' and exiled members' run nothing. | — |
| Exile | Listed users hold only the `Exiled` role and see only `#exile`: applied on join (before onboarding), at startup and by `/setup`; a role they gain is taken off again at once. A role the bot can't take off (Server Booster, ...) that still shows them a channel is reported. List them in `config.toml` `[exile] user_ids` (taking an ID out lets them back in at the next start or `/setup`), or with `/exile add` (a user ID works for someone not in the server). `#exile` shows `content/exile.md`, which `/setup` posts and updates. They may only run `/feedback`. A moderator lets someone out by taking the `Exiled` role off them by hand: they leave the list, get their roles back (or onboarding), noted in `#mod-log` (taken off while the bot was offline: let out at startup if the audit log shows a moderator did it, else `Exiled` goes back on with a `#mod-log` line, and the moderator takes it off again); someone `/exile add`ed who isn't in the server stays listed until they join, then take `Exiled` off them; one listed in `[exile] user_ids` gets `Exiled` straight back instead, with a `#mod-log` line saying to take their ID out of the config. At startup and on `/setup` the bot lets out anyone holding `Exiled` who isn't on the exile list (a release cut short by a restart), noted in `#mod-log`: exile with `/exile add`, not by giving the role by hand. | `/exile add/list` (server mods, optional) |
| Posts | `content/announcement.md` → `#announcements`, `content/rules.md` → `#rules`, `content/exile.md` → `#exile` (also posted by `/setup`). Edit the file, deploy, rerun: posted messages are edited in place. A line of `---` starts a new message; `{#channel}` becomes a link; `<!-- -->` comments aren't posted. | `/post announcement\|rules\|exile` (server mods) |
| Channel guides | `/setup` gives every layout text channel a one-line topic (`layout/spec.py`) and pins a short guide of the commands that fit its scope (`layout/guides.py`): each team's general channel (team moderators, team commands), `#hockey-general` (league-wide commands), `#the-books`, `#news`, `#swear-jar` and the staff `#moderators` reference. Changed guides are edited in place; deleted ones reposted. | — |
| Boarding | `#boarding` (Community, read-only, reactions allowed) is the starboard. A post's score is its unique reactors: each member once however many emojis; the author, bots and new accounts (reactors whose Discord account is under `[boarding] min_account_days` (7) old, or who joined the server under `min_member_days` (3) ago) not counted. Posts by bots and webhooks are never boarded (link-fixer reposts are, as their member's). When it beats the server average by more than one standard deviation (average over every reacted post from the last 30 days not yet boarded, itself left out; at least `[boarding] min_reactors` (3), and only after `min_history` (20) reacted posts), the bot re-counts from Discord, then its webhook posts a Vezina line (how many reacted, with which emojis, who, where, when, a jump link) followed by a copy of the post as its author, named "Name (boarded)" (no pings). The original is never touched; if it is deleted, its #boarding posts go too. Only posts every member, minors included, can see are boarded (no team, staff, restricted, NSFW or private-thread channels), and only within `max_age_days` (7), after which who reacted is forgotten. | — |
| Swear jar | Counts each member's swearing per word, with the same matcher as auto-moderation's excess-cussing check (`datasets/profanity.txt` less `/wordlist remove`, so leetspeak, spacing and repeated letters count; mild words like "damn" and "wtf" too; slurs and NSFW words are removals, never counted). Only messages moderation leaves up count (not removed ones, not edits), in every channel except the Staff, Archive and Exile categories, `#exile` and `#swear-jar`; bots, webhooks and app replies don't count. Every member is counted, whether or not they joined the channel. The opt-in, read-only `#swear-jar` (Community; only the `[roles] swear_jar` role, "Swear Jar", sees it: members pick it with 🤬 in `#role-select`) gets one line per swearing message: who (an @mention that never pings), in which channel ("a private channel" for one not every member, minors included, can see, like those `#boarding` never reposts from), when, and their total, never the word, a quote or a link (no pings; batched every 5 s; dropped while the channel is missing). `/swearers [word]` answers publicly (no pings) with the top 10, overall or for one word, which covers its listed spellings and longer forms ("fuck" also counts fucks, fucking, fucker...; "prick" and "pr1ck" are one word). A counted message that is deleted later (by its author, a moderator, auto-moderation or a purge) has its counts taken back, without a line. `/cutover swears` (moderators) counts earlier messages: the history of every counted channel and thread the bot can read (archived public threads and forum posts too), same rules, current members only, in the background; each message counts once, so rerunning it or overlapping live counting never counts twice, and nothing is posted to `#swear-jar`. The reply (and a `#mod-log` line) gives the messages read, the swearing messages newly counted and the channels skipped for lack of access. No cooldown on `/swearers`. Counts are all-time; a member who leaves has theirs deleted with their profile after `[privacy] retain_departed_days` (90) and is left off the boards meanwhile. | `/swearers [word]` |
| Passive praise | Thanks or an insult aimed at the bot gets a reaction, `[praise] praise_emoji` (❤️) or `insult_emoji` (😢), and `#mod-log` an entry. Aimed at it: naming it ("thanks Vezina", "Vezina, you rock", "thanks for the stats, Vezina", "god I hate Vezina"; `[praise] aliases`, its server nickname and its or its role's @mention count as its name), or a bare "thanks", "ty", "good bot" or "fuck off" in a reply to one of its own messages (not its webhooks' posts, nor in `#feedback`, `#mod-reports` or `#mod-log`, where its posts carry members' words) or in a message opening with its @mention ("@Vezina can you post the lineup? ty"). The phrases are `datasets/praise.txt` and `insults.txt` ([datasets/README.md](datasets/README.md#praisetxt-and-insultstxt)), read sentence by sentence and clause by clause like the word lists (leetspeak, repeated letters, spacing); an insult beats praise ("thanks for nothing, Vezina"). Left out: the Vezina Trophy ("the Vezina", "Hellebuyck's Vezina", "won the Vezina", "Vezina voting", "Vezina-calibre", a message about awards), the name in another clause ("thanks, Vezina is down", "Hellebuyck for Vezina, thank you"), an echo question ("Vezina? Thanks"), thanks or insults aimed at anyone else, quoted lines, quotes and code; a missed heart is preferred to a heart on trophy talk. Only messages moderation leaves up count; bots, webhooks and DMs never. The entry: who, where and a jump link, the `[praise] context_messages` (5, at most 10) messages before it, oldest first (the bot's own too: often what is thanked; a webhook's post by the name it shows), and the message itself, one quoted line each (clipped, links defanged, "+N files", no pings, the date when over 12 hours older), journaled as `vezina_praise` / `vezina_insult`; at most one entry per member every `log_cooldown_minutes` (10, kept in memory; the reaction is still added). Needs Add Reactions and Read Message History: a reaction or history read Discord refuses is logged, never an error, and the entry then says the earlier messages couldn't be read. `[praise] enabled = false` turns it off. | — |
| Refresh | Runs the periodic updates now instead of waiting: redraws standings and stock tickers, checks the game schedule (opens/archives channels as due), polls feeds (or backfills them, `backfill_days`). Reports each part. | `/refresh [all/standings/tickers/games/feeds]` |
| Role order | Orders the roles: `[roles] admin` (Bettmens), the moderator roles, Vezina, Server Booster, the team roles (A→Z), other coloured roles, uncoloured ones. Strips every permission from team roles (their access comes from categories and channels). Only moves roles below the bot's own (roles above it get a note: drag them yourself), and never changes which roles a role with Administrator, Manage Roles, Kick/Ban/Timeout Members, Manage Nicknames or Manage Server outranks, nor what the top role of a member holding one outranks: those stay in place (nothing moves when @everyone holds one, or when a team role can't be stripped). Run as `/setup`'s last step; what it did, and what it left for you, is in `/setup`'s report. | `/setup` |
| OG Blackjack | The `OG Blackjack` role (no permissions, not hoisted, not mentionable, no colour) opens the `freaks-1` and `freaks-2` voice channels: only its holders and moderators may see and join them (exiled members never). `/setup` creates the role when it is missing and sets those channels' permissions; moderators give it by hand. | — |
| Change log | What changed since the last tagged release, in plain language (`src/vezina/changelog.md`, shipped with the bot; its `<!-- baseline: X -->` names that release). `announcement:True`: the short version for members; `version:`: one release. Only the caller sees it. | `/change-log [version] [announcement]` |

## Betting

Off unless `[parlays] enabled = true`. Off, there is no betting at all: no
betting command (`/bet`, `/bets`, `/odds`, `/props`, `/bet-history`,
`/bet-void`, `/bet-status`) and no `/balance`, no odds calls, no odds cache
file, no settlement; `/leaderboard` shows net worth alone, and the
`#the-books` topic and guide leave betting out (`/setup` updates them). Bets placed while it was on stay open, untouched (their stakes
still count in net worth); once it is back on, the first sweep settles them
from the NHL's results, or voids them if their game never became final within
`void_after_hours`. Until then their stakes are frozen: there is no
`/bet-void` to refund them. Turn betting off for good only once no bet is open
(`SELECT count(*) FROM parlays WHERE status = 'open'`).

Members bet their stocks game points on NHL games: one wallet (`/balance`
shows the cash, the shares at current prices, the open bets and the net worth;
`/stocks portfolio` and `/leaderboard` count open bets at their stake).
Betting needs a finished onboarding, like trading.

**Rules** (as a real sportsbook):

- Markets: moneyline (who wins, overtime and shootout included), puck line
  (usually ±1.5 goals) and total (over/under the game's goals). Every leg is
  graded on the final score with overtime and the shootout: the NHL credits
  the shootout winner one goal, as sportsbooks do. Player props too: see
  [Player props](#player-props).
- One leg is a game bet (a player bet when it backs a player prop); legs on
  different games, at most one per game, make a parlay. A win pays the stake × every leg's decimal odds multiplied,
  rounded down to a whole point, stake included. A parlay loses as soon as any
  leg loses. One leg per game holds for props too: a game's bets move together
  (a player's goal, his points, his team's win), so multiplying their odds
  would overpay.
- A same game parlay combines bets on one game instead (with player props
  offered): 2 legs or more (up to `max_legs`), at most one game bet (winner,
  puck line or total: never the winner and the total together) plus player
  bets, one per player, and never two players both backed to score the first
  goal (or the last). No odds source prices such legs together, so their odds
  multiplied are trimmed × `[parlays] same_game_factor` (0.85) for each leg
  after the first: legs at 1.666 and 2.05 make 3.415 × 0.85 = 2.903. One whose
  trimmed odds would be 1.00 or less is refused. It loses as soon as any leg
  loses, and keeps the factor it was placed with: like DraftKings, a push or
  void leg drops out and the rest are re-priced the same way (one leg left pays
  as that leg alone, even when that is more than the whole bet would have paid; a
  win never pays less than the stake), capped by the `max_payout` in effect
  when it was placed.
- A leg that lands exactly on a whole-number line pushes; a game postponed or
  cancelled, or not final `[parlays] void_after_hours` (48) after its start,
  voids its legs. Push and void legs drop out at 1.00 (a parlay left with one
  leg pays as that leg alone); a bet whose every leg pushed or was voided is
  refunded, and so is a win that pays back no more than the stake (a same
  game parlay re-priced below 1.00 after a void, or `max_payout` at or below the
  stake).
- Bets close at puck drop: a slip with any game started is refused. A bet is
  placed with `/bet` only. Odds are locked when the bet is placed: its
  slip shows the legs, the combined odds and what a win pays as it is built,
  and sending its Place form places the bet, unless a price moved since the
  slip showed it (the slip then shows the new prices: Place again) or a leg's
  game started or its line moved (that leg comes off the slip). A member gets
  one try every 15 seconds, whichever of their slips they use (a try that
  places nothing doesn't count). A placed bet can't be cancelled.
- Limits (`[parlays]`): `max_legs` (10, at most 10), `max_open` bets per member
  (10), `max_stake` and `max_payout` (0 = none); `same_game_factor` (0.85,
  above 0 and at most 1, in thousandths) trims a same game parlay's odds. The
  stake comes out of cash, and cash can run down to 0: nothing tops it back
  up but the daily income (25 points to every member at 9 AM Mountain time).
- Moderators can void a bet or one of its legs (a palpable odds error, a bug)
  with `/bet-void id reason [leg]`: the stake is refunded, or the leg drops
  out at 1.00 (a same game parlay's other legs are re-priced); a line goes to
  `#mod-log` and the owner is told.

**Commands** (answers only the caller; `public: True` posts it in the channel,
mentioning no one):

| Command | What |
|---|---|
| `/odds [team]` | the moneyline, puck line and total of the games in the next 36 hours, in American and decimal odds, with the bookmaker and the prices' age |
| `/props game [player]` | a game's player props (fetched when asked, see [Player props](#player-props)), the most likely first, or one player's |
| `/bet` | a bet slip only you see, built from menus; its kind follows from its legs. The first leg: a game (the 25 soonest not started that have odds), then Winner, Puck line, Total goals or Player bets (when props are offered: a team, a player, then his bet; the game's props are fetched then, as `/props` fetches them), then a side or line with its odds: alone it is a game bet (or a player bet). From one leg, Add leg asks the Bet type: Add another game (a parlay: one leg per game, so its games already on the slip aren't listed; then a game, its bet type and a side) or Add player bet (a same game parlay: straight to a team, a player and his bet on this game, one per player, only what its legs leave; its game bets aren't offered, as on the bet page). A parlay's Add leg goes on to another game, a same game parlay's to its game's player bets; taking legs off back to one asks again. Remove leg, Clear; Place asks for the stake (and shows your cash) and whether to post it to #the-books (its slip, mentioning no one), then places it. The slip names its kind (game bet, player bet, parlay, same game parlay) and says what Add leg does, shows the combined odds (a same game parlay's trimmed, and how), and what a win pays once a stake was entered; it closes after 14 minutes |
| `/bets`, `/bet-history [page]` | your open bets, each leg ✅ won / ❌ lost / ⏳ pending / ➖ push or void; your settled bets, newest first, and your record (W-L-P, staked, returned, profit, best hit) |
| `/leaderboard` | the top 10 members by net worth (cash, shares at current prices, open bets at their stake), each with their profit from settled bets; the stocks game's board too (always public; registered with betting off, without the betting column) |
| `/balance` | your one wallet, with a chart of your net worth over the last 14 days (worked back from your wallet now through your trades, bets and daily income, shares at each day's prices) |
| `/bet-void`, `/bet-status` | moderators (hidden from members): void a bet or leg; the odds source, its last and next calls and the credits used and left this month |

**Odds** come from `[odds] provider`: `nhl` (default), the betting-partner feed
of the NHL's own site, free and keyless (`nhl_country` `US` = DraftKings, `CA`
= FanDuel), or `the-odds-api` ([the-odds-api.com](https://the-odds-api.com),
`ODDS_API_KEY` in `.env`), which can also be the `fallback` when the feed fails
or has no prices. The Odds API is metered: the free plan has 500 credits a
month and a call costs 3, so the bot calls it only on game days (600, 120 and
30 minutes before the day's first puck drop and 30 before each later wave),
never past `requests_per_month` less `reserve`; the reserve is for bets on
stale odds, refreshed on demand only when a game starts within 24 hours. A
spent quota stops calls until next month, a bad key until a restart; a rate
limit pauses them an hour. Odds older than `[parlays] bet_max_age_minutes` (60)
are refreshed before a bet, else not offered. They count as fresh only while a
game not started has prices that new: until late morning the NHL's feed still
lists the day before's games (started), so then a bet, `/odds` or the bet page
asks the fallback on demand for the day's games, even right after the feed.
Those on-demand calls to a metered source spend at most
`on_demand_credits_per_day` (6: two calls) in any 24 hours; 0 = only on
schedule. Every price is cached in
`var/odds.sqlite3` (`[odds] cache_path`), a disposable file apart from the
database: a bet keeps its own copy of its odds.

**Settlement**: when a game ends (and in a sweep every 5 minutes: restarts,
postponements), its legs are graded from the NHL's final score and each bet
they decide is paid into cash, once. A public bet's slip in the channel is
edited as its legs are graded, and once the bet settles (won, lost, or
refunded, `/bet-void` and `/debug settle-example` included) the bot replies
to the slip with how it went, mentioning no one: "@member won: 3-leg parlay
#12 paid 640 points (+540).", "@member lost: game bet #13 (25 points).",
"@member's game bet #14 was refunded (25 points)." (a plain message in the
slip's channel when the slip was deleted or the reply is refused). A voided
leg that doesn't settle the bet posts nothing. Each bet's outcome is posted
once (`parlay_outcome_posts`, so a restart never repeats it); a failed post
is tried again by each sweep, 12 tries in all (about an hour), then given
up. A private bet's owner gets a DM when it settles (`[parlays]
dm_results`).

**Three Stars**: after each betting day, `#the-books` gets one post with
the day's three biggest winners (`vezina.parlays.stars`), mentioning no one.
A betting day is an Eastern date, and a bet belongs to the day of its last
leg's game (a parlay across two nights counts on the second). The post comes
once the day is over and all its bets are settled, or at the latest the next
day at noon Eastern with what has settled (it says how many bets are still
open). Stars are the members with the biggest profit on the day's settled bets
(payout minus stake, summed: a loss counts against them, a refund counts
nothing), profit above 0 only, members who left skipped; ties go to the bigger
single payout, then to the one whose best bet settled first. Each line has the
member, their profit and their best bet (the day's won bet paying the most),
the 1st star (⭐⭐⭐) first. No winner, no post. A day is posted once
(`three_stars_days`, so a restart never repeats it); a failed post is tried
again each sweep until the next day ends, then that day is skipped. The debug
example games' bets count only with `[bot] debug` on.

### Player props

Bets on a player in one game: over/under his goals, assists, points, shots on
goal, blocked shots, power-play points or (a goalie's) saves, or yes/no on him
scoring at all, the first goal or the last goal. They come from The Odds API
only (the NHL's partner feed has none, and no free source was found), so they
need `ODDS_API_KEY`; `[odds] prop_markets = []` turns them off.

- **Fetched only when asked**: `/props game`, Player bets on a game in
  `/bet` (or placing a prop leg on props over `bet_max_age_minutes`
  old) fetches that one game's props, only
  within `[odds] props_hours_before` (8) of puck drop, at most once per
  `bet_max_age_minutes` (60) a game (an answer with no props yet, which costs
  nothing, again after `min_refresh_minutes`).
- **Credits**: a call costs one credit per market that has prices (5 with the
  default `prop_markets`; up to 10 bookmakers count as one region), read from
  the API's `x-requests-last` header (else counted at its worst). Props never
  dip into `reserve`, and spend at most `props_credits_per_day` (100) in any 24
  hours, or less: what is left of the month beyond the reserve, shared evenly
  over the month's days left (used is the larger of the API's `x-requests-used`
  count and ours; left never exceeds its `-remaining`). `/bet-status` shows
  what they spent.
- **What a night costs**: about 7 games a night (1,312 games over ~190 game
  days), each fetched once or twice while members bet on it, is 7 × 1.5 × 5 ≈
  50 credits, so about 1,300 over a month's ~26 game nights; 13 games
  refreshed hourly over their last 4 hours would want 13 × 4 × 5 = 260, which
  the default cap stops at 100 (3,000 a month at most). The free plan's 500
  (400 beyond the reserve) shares out to about 12 a day: two games' props a
  day. For props every night take the $30 plan (20,000 credits a month): room
  for `props_credits_per_day = 300` (and for `the-odds-api` as the odds
  `provider` too, about 15 credits a day).
- **Players**: the bookmaker's names are matched to the two teams' NHL
  rosters (accents, dots, hyphens, short first names and initials don't
  matter); a name two players share (Vancouver's two Elias Petterssons) or no
  one on the rosters isn't offered, nor a player two of a bookmaker's names
  match (a namesake not on the rosters). A line priced on both sides must add
  up to a plausible margin (one side unusably priced drops the line); a price
  longer than +10000 isn't offered.
- **Grading** on the NHL's official stats, once the game is marked official
  (or 6 hours after its start): goals, assists, points, shots and blocked shots
  from the boxscore, overtime included, the shootout never (its deciding goal
  is no player's goal, its saves no saves); power-play points and the first
  and last goal from the scoring summary (empty-net goals count; a game
  scoreless until the shootout has no first or last scorer). A player who
  doesn't play (scratched, or no time on ice) voids the leg, and so does a
  saves bet on a goalie who doesn't start (a starter pulled mid-game is graded
  on his saves). A stat correction after a leg is graded doesn't change it.
  A boxscore the NHL can't serve right now leaves the leg for the next sweep,
  however late; one it doesn't have, or can't be read, voids it after
  `void_after_hours`.

### Bet page

A small web page served by the bot itself (`vezina.web`, `cogs.web`; no
second process), where a member builds and follows a bet in the browser
through a private link. Off by default: `[web] enabled = false` opens no port,
shows no link and changes nothing else (but turns off, at startup, every link
left from when it was on: nothing would turn off one posted meanwhile, so
members open `/bet` again for a new one once it is back on). It needs `[parlays] enabled = true`
and `[web] public_url` too; the bot refuses to start otherwise, naming the
setting.

What members do:

- `/bet` answers with its panel and an **Open in browser** button: the
  member's private link to the same slip. The page shows the stake at the
  top, one row per leg (game, bet type, then a side; or Player bets: team,
  player, bet) with its odds and the running cashout on the right, and
  **+ Add leg** for another row. The rules, prices and limits are /bet's: the
  page builds every slip the panel allows and nothing it refuses.
- The panel and the page edit one slip: a change on either shows on the
  other (the panel's **Refresh** reads it again). The slip is placed once,
  from either side; a placed bet appears in `/bets` and posts or DMs exactly
  like one placed on Discord.
- After placing, the same link shows the bet: each leg's status (open, won,
  lost, push, void), what it pays and its result, read again every minute
  until it settles. A bet placed on Discord gets the link too, on its receipt
  (**See it in your browser**).
- A slip's link works for `[web] link_hours` (24); a placed bet's while the
  bet is open and for 30 days after it settles. Any other address shows one
  plain "Not found" page, whether a link was ever there or not.

The link is a secret: whoever has it can place bets with the member's cash.
It is only ever sent to the member (ephemeral replies), never in public
posts or in the bot's logs (they name a link by its hash's first characters).
A member has one live slip link: opening `/bet` turns off their older ones
(an older panel carries on without its link). A link posted in the server
(new or edited message, even one moderation removes) is turned off at once;
a member's message showing it is removed (it doesn't show in #mod-log) and
its author told by DM. Moderation reports, #mod-log and the logs show such a
link with `hidden-bet-link` in place of its secret part, and VirusTotal is
never asked about it (moderation still checks a message as it was written).

The page listens on `[web] host`:`port` (`127.0.0.1:8080`), never meant to be
reached directly: put a reverse proxy with TLS in front of it, on your
domain, proxying to `localhost:8080`, and set `public_url` to that domain
(`"https://bets.example.com"`, a whole host: no path, no trailing slash;
the page loads its files from the host's `/static/`): links start with it.
With Caddy:

```text
bets.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

Keep the proxy's access log off, or keep it from recording paths: a link's
path is its secret. Caddy logs no requests unless a `log` directive asks; with
nginx, put `access_log off;` in the page's `location`. The proxy's *error*
log records the path too, each time it can't reach the bot (every restart):
Caddy's `http.log.error` entries carry `request>uri` (delete it with a
`filter` log format), and nginx's `error_log` lines carry `request: "GET
/<link>..."` (raise that server's `error_log` level to `crit`); else treat the
proxy's logs as secret. The page's own per-IP limit sees only the proxy's
address, so give the proxy a per-client rate limit too (nginx `limit_req`, a
rate-limit module for Caddy).

The page trusts no `X-Forwarded-*` header for anything security-relevant.
It answers `GET /healthz` with `ok`, serves its static files (`page.js` and
`style.css`, no build step, nothing from other sites) from the package under
`/static/`, and every other address with one plain 404 page. Writes must be
JSON with the page's own header (another site can't send them), bodies over
16 KB are refused, and a link is limited to about one request a second (a
burst of 60); addresses that find no link are limited per client IP. Its
responses carry a strict Content-Security-Policy (only its own files, no
frames), `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
`Cache-Control: no-store` (static files: `no-cache`) and a blank `Server`
(no versions); a request aiohttp can't parse at all gets aiohttp's own bare
400 without them. A connection that sends no complete request is closed after
75 seconds. While the bot is starting (or reconnecting to Discord) and hasn't
loaded the server's members yet, a live link answers "The bot is starting: try
again in a moment." rather than "Not found", and keeps working after.
aiohttp's access log is off: a link's path is a secret (the error aiohttp logs
for a request it can't parse shows it as `/hidden-bet-link`). A port already in
use is logged ("the bet page could not listen on ...") and the bot runs on
without the page; once it listens it logs "bet page listening on http://...".

Under podman the page listens on the container's own interface (compose sets
`VEZINA_WEB_HOST=0.0.0.0`, which wins over `[web] host`), and `compose.yaml`
publishes it on the host from two `.env` variables: `VEZINA_WEB_BIND`, the host
address (default `127.0.0.1`, this host only), and `VEZINA_WEB_PORT`, the host
port (default: a free one podman picks, so a taken port never stops the bot
starting). With `[web] enabled = true`, keep `port = 8080` (the container side),
pick a free host port (check with `ss -ltn`) and set it in `.env`:

```bash
VEZINA_WEB_PORT=8080   # host 127.0.0.1:8080 -> the container's 8080
```

then `podman compose down && podman compose up -d` and point the proxy at
that host port. Leave `VEZINA_WEB_BIND` at `127.0.0.1`: `0.0.0.0` is every
interface of the host.

## Who sees which commands

Discord hides a command from members who lack its permission
(`vezina.permissions`); every command also checks its tier when run.
`tests/test_command_tiers.py` fails if a command is added without a tier.
`commands.yml` lists every command and subcommand with who may run it, and the
text macros (`!bal`, `!period`, ...), which everyone may type.

| Tier | Visible with | Commands |
|---|---|---|
| Administrator | Administrator | `/setup`, `/cutover` (only with `[bot] setup = true`; moderators may still run its `plan`, `unmap-role` and `swears`); the Ban button on reports |
| Moderator | Manage Server | `/feed`, `/refresh`, `/skrum`, `/teammod`, `/exile`, `/wordlist`, `/links`, `/post`, `/change-log`, `/bet-void` and `/bet-status` (both only with `[parlays] enabled = true`), `/debug` and `/gamesim` (both only with `[bot] debug = true`) |
| Team moderator | Manage Messages (their category's overwrite) | `/team`, `/teamgif` (only inside their team's category) |
| Everyone | — | `/nominate`, `/gifs`, `/schedule`, `/nextgame`, `/tv`, `/contract`, `/period`, `/score`, `/updates`, `/stocks`, `/leaderboard`, `/odds`, `/props`, `/bet`, `/bets`, `/bet-history` and `/balance` (all but `/leaderboard` only with `[parlays] enabled = true`), `/newsfeed`, `/swearers`, `/feedback`, `/report` |

Moderators are members of a moderator role: `[roles] moderator_id` (the main
one) and `moderator_ids` (any others), or, while neither is set, the role named
`[roles] moderator`. Every moderator role is a moderator everywhere: commands,
the Staff category and every other channel's moderator access, `#mod-reports`
pings, the Archive, scheduled events, `/setup`'s role order, and none may become a team
role. `/setup` gives each Manage Messages, Timeout Members, Create Events and
Manage Events (it never removes a permission, never recolours a role configured
by ID, and never creates a role for a configured ID it can't find: it says so);
the bot can't grant Manage Server (it doesn't hold it), so add that to each role
by hand once: `/setup` reports it while it's missing. Per-role overrides under
Server Settings → Integrations take precedence over these defaults.

Only moderators and admins may add scheduled events: `/setup` takes Create
Events and Manage Events from `@everyone` and every other role (staff roles,
`[roles] admin` included, and the bot's own role aside; other bots' roles,
Server Booster and other integration roles are stripped too) and clears
channel/category overwrites that allow them to anyone else
(`cogs.event_perms`). An event created by anyone else (a role edited by hand
later, another bot) is deleted as it appears and noted in `#mod-log`. It names
roles above the bot's, and roles the bot holds itself, for you to fix by hand,
and asks for both permissions on the bot when it lacks them.

## Running

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh   # once
uv sync
cp .env.example .env                 # set DISCORD_TOKEN and VEZINA_GUILD_ID
cp config.example.toml config.toml   # optional; every key has a default
uv run python -m vezina
```

`uv sync` also installs the dev tools (pytest, ruff, pyright). Type-check with
`uv run pyright`; editors can use `.venv/bin/pyright-langserver --stdio`. The
pyright wrapper downloads its own Node.js, which needs `libatomic`
(`dnf install libatomic` / `apt install libatomic1`).

### Production (systemd)

Copy the repo to `/opt/vezina`, create a `vezina` user, then install
`deploy/vezina.service` (instructions in the file):

```bash
sudo useradd --system --home-dir /opt/vezina --no-create-home --shell /usr/sbin/nologin vezina
sudo git clone /path/to/vezina /opt/vezina && cd /opt/vezina
# Python inside /opt/vezina: uv's default (~/.local/share) is unreadable by vezina
sudo UV_PYTHON_INSTALL_DIR=/opt/vezina/.python uv python install 3.12 --no-bin
sudo UV_PYTHON_INSTALL_DIR=/opt/vezina/.python uv sync --frozen --no-dev
sudo mkdir -p var data/team_gifs   # writable, with datasets/ (in the checkout)
printf '[bot]\ndb_path = "/opt/vezina/var/vezina.sqlite3"\n' | sudo tee config.toml
sudo chown -R vezina:vezina /opt/vezina
sudo chown root:root .env && sudo chmod 600 .env   # systemd reads it as root (EnvironmentFile)
```

Updating:

```bash
cd /opt/vezina
sudo -u vezina .venv/bin/python scripts/backup_db.py --dest var/backup/pre-update   # safe while it runs
sudo git -c safe.directory=/opt/vezina pull --ff-only
sudo UV_PYTHON_INSTALL_DIR=/opt/vezina/.python uv sync --frozen --no-dev
sudo chown -R vezina:vezina /opt/vezina && sudo chown root:root .env && sudo chmod 600 .env
sudo systemctl restart vezina && journalctl -u vezina -n 50   # "logged in as ..."
```

Rolling back: `sudo systemctl stop vezina`, `sudo git -c
safe.directory=/opt/vezina checkout <previous commit>`, the `uv sync` and `chown`
lines, restore the pre-update database (see [Backups](#backups)), `sudo
systemctl start vezina`. Logs: `journalctl -u vezina`.

The unit sandboxes the bot (read-only code, no home directories, no extra
privileges); only `var/` (the database, `modlog.jsonl`, quarantine `evidence/`),
`data/team_gifs/` and `datasets/` (`/wordlist` writes `custom.txt`) are
writable. Stopping sends SIGINT (SIGTERM works too): the bot closes cleanly
(every cog unloaded, the VirusTotal queue saved, the database closed) within
`TimeoutStopSec=30`.

The bot token and the database are secrets: keep both mode `600`, never in git.
The bot creates its files owner-only (umask `077`, in the container too).
The database holds members' minor status and genders: a member who leaves has
their profile, moderation reports, swear jar counts, `/updates` subscriptions and stocks
game data (their bets included, open ones too) deleted after
`[privacy] retain_departed_days` (default 90). The moderation journal
(`modlog.jsonl`) holds deleted and edited message text and, like `#mod-log`,
the few messages before each thanks or insult aimed at the bot (passive praise:
other members' text too; `[praise] context_messages = 0` keeps only the message
itself). It is never pruned by the bot: it is a secret too (mode `600`), rotate
or trim it by hand.
Quarantine evidence (`evidence/*.zip` beside the database, mode `600`) is likely
malware: never open it outside a sandbox; delete it by hand once handled.

### Podman

`compose.yaml` runs the bot under rootless podman (`podman compose` /
`podman-compose`). Everything persistent sits in the repo root, gitignored:
`.env` (passed as environment), `config.toml`, `var/` (the database) and
`data/team_gifs/`. Compose sets `VEZINA_DB_PATH=/app/var/vezina.sqlite3`, which
overrides `[bot] db_path`, so the database always lands in `var/`. `datasets/`
(word lists; `/wordlist` writes `custom.txt` there) and `content/` are mounted
from the checkout, not built into the image. The container
runs as your own UID (`userns_mode: keep-id`) with a read-only root filesystem,
no capabilities, at most 1 GB of memory and 256 processes (it uses ~200 MB),
and creates its files owner-only.

`config.toml` must exist here, even empty: for a missing one podman compose
creates a directory in its place, and the bot stops with "/app/config.toml is a
directory, not a config file" (remove the directory, then create the file).

```bash
cp .env.example .env                 # set DISCORD_TOKEN and VEZINA_GUILD_ID
cp config.example.toml config.toml   # required (an empty file is fine)
mkdir -p var data/team_gifs && chmod 700 var data/team_gifs
chmod 600 .env config.toml
podman compose up -d --build
podman logs -f vezina
```

`.env` also sets compose's own names: `VEZINA_CONTAINER` (default `vezina`,
the container `podman logs`/`inspect` take) and `VEZINA_IMAGE` (default
`localhost/vezina:latest`). A second checkout on the same host (a dev copy)
must set both, and `VEZINA_WEB_PORT` if it publishes the bet page, to other
values; the commands here use the defaults.

Updating:

```bash
git pull
podman compose build    # the new image, while the bot still runs
podman compose down     # stop (cleanly, up to 30 s) and remove the old container
b=var/backup/pre-update-$(date +%Y%m%d-%H%M) && mkdir -p "$b" && cp -a var/vezina.sqlite3* "$b"/
podman compose up -d    # a new container, on the new image
podman logs --since 2m vezina   # "logged in as ..."
```

`podman compose up -d --build` alone is not an update: it rebuilds the image,
but podman-compose keeps a running container (it recreates one only when
`compose.yaml` changes), so the old code keeps running and nothing says so.
After an update, `podman inspect vezina --format '{{.Image}}'` must equal
`podman image inspect localhost/vezina:latest --format '{{.Id}}'`. The copy
is taken while the bot is stopped (a plain `cp` of a database in use can be
torn). Rolling back (migrations only go forward, so the old code needs the old
database), with `$b` the backup folder:

```bash
podman compose down                  # stop the new bot first
rm -f var/vezina.sqlite3*            # the database and any leftover -wal/-shm
cp -a "$b"/vezina.sqlite3* var/
git checkout <previous commit>
podman compose build && podman compose up -d
```

To start it at boot, run `loginctl enable-linger` once and `systemctl --user enable
podman-restart.service` (it restarts containers with `restart: unless-stopped`).
Don't run this and the systemd install ([Production](#production-systemd), above)
at the same time: two processes on one token double every action.

`podman compose down` stops the bot with SIGINT and waits 30 s
(`stop_grace_period`): it closes cleanly (every cog unloaded, the VirusTotal
queue saved, the database closed), usually in a second or two. A
plain `podman stop vezina` waits only podman's default 10 s: use `podman stop
-t 30 vezina`. `restart: unless-stopped` restarts a bot that crashes; there is
no healthcheck (podman runs those from systemd timers), so a hung bot is only
seen in the logs. `podman logs` shows the current container only: every update
makes a new one, and the older runs are in the journal, `journalctl --user
CONTAINER_NAME=vezina --since -3d`.

The base images are pinned by digest in `Containerfile`: a build always uses
those exact images, never a newer Python or Debian by itself. To take their
security updates, pull the tags, paste the new digests (the commands are in
`Containerfile`) and update as above.

### Backups

`scripts/backup_db.py` copies the database safely while the bot runs (SQLite's
online backup API through Python's own `sqlite3`: no `sqlite3` command needed;
a plain `cp` of a database in use can be torn, or miss the latest commits still
in `vezina.sqlite3-wal`). It writes `var/backup/vezina-<UTC time>.sqlite3`
(mode `600`), checks it, and keeps the newest 14 (`--keep`). Run it from the
checkout, daily:

```bash
python3 scripts/backup_db.py                 # podman: the host's python3
# crontab -e:  17 4 * * *  cd /path/to/vezina && python3 scripts/backup_db.py
```

The systemd install has a timer for it: `deploy/vezina-backup.timer`
(instructions in `deploy/vezina-backup.service`). Back up the rest of the
bot's state with it, and keep the copies off the host, encrypted (members'
ages and genders, deleted messages, the token):

- `var/backup/` (the database copies), `var/modlog.jsonl`, `var/evidence/`
- `data/team_gifs/`: the database names files in it, so restore the two together
- `datasets/custom.txt`: `/wordlist` edits (git-ignored, not in a fresh clone)
- `config.toml` and `.env`

```bash
tar czf vezina-state-$(date +%F).tar.gz var/backup var/modlog.jsonl var/evidence \
    data/team_gifs datasets/custom.txt config.toml .env   # a missing one is reported, the rest kept
```

Leave out `var/odds.sqlite3`, the betting odds cache (there only with
`[parlays] enabled`): it is disposable (a bet keeps its own odds in the
database). Deleting it with the bot stopped is safe: it is created again empty
and refilled, at the cost of the next odds calls.

Restoring a backup: stop the bot (`podman compose down`; systemd: `sudo
systemctl stop vezina`), `rm -f var/vezina.sqlite3*` (the database and its
`-wal`/`-shm`), copy the backup to `var/vezina.sqlite3` (systemd: as `sudo -u
vezina`), put back `data/team_gifs/` from the same day, and start it again. The
database is only ever copied while the bot is stopped, or with `backup_db.py`.
An older backup needs the code of its time (migrations only go forward): see
rolling back above.

### Discord application settings

- Privileged intents: **Server Members** and **Message Content**.
- Turn **Public Bot** off. The bot serves one guild (`guild_id`): it ignores
  events from any other server and leaves servers it is added to later.
- Invite with the `bot` and `applications.commands` scopes and only the
  permissions the bot uses (`vezina.bot.BOT_PERMISSIONS`; the bot logs a ready-made
  invite link when it isn't in the configured guild): Manage Roles, Manage
  Channels, Manage Expressions, Manage Webhooks, Manage Messages, Manage Threads,
  Moderate Members, Move Members (exile disconnects from voice), Ban Members, View Audit Log (for `#mod-log`),
  Create Events and Manage Events (game events; deleting members' events), Use
  External Apps (unused: Discord lets the bot deny only permissions it holds), plus
  view/send/embed/attach/react/history, Send Messages in Threads, Use External
  Emojis and Connect. Move the bot role above all team roles.
  `/setup` gives the bot role access to the channels it hides from `@everyone`.
  `/setup` denies Use External Apps to `@everyone` in read-only channels and to
  Unverified and Exiled where they can look, so a user-installed app's reply there
  is shown only to the member who ran it. A bot invited without that permission
  leaves it out and says so in the `/setup` reply: give the bot's role Use
  External Apps and re-run `/setup`.
  **Don't grant Administrator**: a leaked token would then control the server.
- Unboosted servers have 50 static emoji slots; 32 are used for team logos.
- Rate limits: a request Discord answers with a 429 holds its route until the
  Retry-After passes, and later requests there are spaced by the window the 429
  revealed (`vezina.services.ratelimit`); 5 requests in a row without a 429
  halve that spacing, so a stray 429 doesn't slow a busy route for long. A
  global 429 holds every route but spaces none (it isn't about one route).
  Interaction responses are never held (Discord drops them after 3 s).

### First run

1. Run `/setup` as an administrator. It creates the layout, uploads team emojis,
   posts the onboarding, team-select, role-select and standings messages. Re-run any time.
2. Give staff the `Moderator` role (name configurable in `[roles] moderator`).
   Then set `[roles] moderator_id` to that role's ID (Developer Mode, right-click
   the role, Copy Role ID) and restart: role names aren't unique, and with an ID
   the bot and `/setup` use that role whatever it is named. To use an
   existing staff role, set `moderator_id` before the first `/setup`, which then
   grants it moderator access and doesn't create a `Moderator` role. List any
   other moderator roles in `moderator_ids` (e.g. `moderator_ids =
   [123456789012345678]`): each gets the same access and permissions.
3. Add feeds with `/feed add url:<rss> team:<ABBR>`.
4. Turn on Discord's **Rules Screening** (Server Settings → Safety Setup / Onboarding: members must accept the rules) and set the **verification level** (e.g. Highest: a verified phone). The bot gives a joining member no role until Discord clears them (a member with a role is exempt from the verification level, and a role added mid-screening completes it), so both apply to everyone. Without Rules Screening the bot can't tell when they passed, and gives Unverified at once, as before.
5. Turn on Discord's AutoMod **Block Mention Spam** rule (Server Settings →
   AutoMod): team roles are mentionable, so anyone can ping a team's fans,
   `/setup` keeps them so, and the bot itself doesn't limit role mentions.

### Cutover (existing server)

Instead of step 1 on a server with history:

1. Invite the bot (it needs to see every old channel to move it; give its role
   View Channels/Manage Channels on private ones). Set `moderator_id` to the
   existing staff role (and `moderator_ids` to any other moderator roles), and
   `[bot] setup = true` to register `/cutover` (restart after changing it).
2. As an administrator, `/cutover map old:#general new:hockey-general` for
   every old channel to keep (history stays; it takes the new channel's access). `/cutover plan` shows the result, including the team roles
   that will be reused: a role named a team's abbreviation or nickname ("TOR",
   "Maple Leafs") is found by itself; `/cutover map-role old:@Leafs team:TOR` for
   any other (a role with moderation permissions, on the role or in a channel
   overwrite, is refused). Do this before the first `/setup`: that is when existing members'
   teams are read from their roles.
   The plan also warns about every channel, category and role the bot can't
   see, manage or rename (an old overwrite denying its role, a hidden
   category, a role above the bot's): fix those first, or give the bot
   Administrator just for the cutover.
3. `/cutover run confirm:True`. Mapped channels become their new channel (the
   reply and `#mod-log` list them); `/setup` builds the rest. Unmapped old channels stay where they are with
   their permissions (a name clash becomes `#old-<name>`): hide, move or delete
   them yourself. Until you do, every member who can see them now still can.
   Members still in onboarding and exiled members can't: every `/setup` denies
   Unverified and Exiled View Channel on each category and channel outside
   Vezina's categories (other permissions untouched).
4. List the users to keep out in `config.toml` `[exile] user_ids` (or `/exile add`), then `/post rules` and `/post announcement`.
5. Optionally `/cutover swears` (moderators): the swear jar counts the old
   messages too (in the background; nothing posted to `#swear-jar`; safe to rerun).
6. Set `[bot] setup = false` again and restart: `/cutover` disappears.

Members already in the server at the first `/setup` (or `/cutover run`) skip
onboarding: they count as adults with gender Unspecified (not a woman: a
moderator gives another gender role by hand), and keep their team if they hold a (reused) team
role; the rest pick one in `#team-select`. Only members who join after that, or
who already hold the `Unverified` role, go through onboarding. Until the first
`/setup`, the bot gates nobody.

## Moderation data

Word lists and domain lists live in `datasets/` (one entry per line, `#`
comments, `re:` prefix for regex lines; `[moderation] datasets_dir` moves it).
`piracy_domains.txt` lines are domains (subdomains included) or a host with a path
(`reddit.com/r/piracy`: that path and below, any subdomain). Links are read as a
browser reads them (`reddit.com\r\piracy`, `reddit。com`, invisible characters,
`/r/./piracy`, a percent-encoded `/r/%70iracy`), and a redirect's destination
(`google.com/url?q=...`) is checked too.
A `re:` line runs with a time limit: one that runs out of time 3 times within 10
minutes is switched off (logged) until restart or until a moderator adds it
again with `/wordlist add`; `/wordlist check` lists the switched-off entries.
Edit and restart. `custom.txt` there is written by `/wordlist` (git-ignored),
which applies at once. What each file does and the PG-13 policy:
[datasets/README.md](datasets/README.md).

### VirusTotal link checks

Off until `[virustotal] api_key` (or env `VIRUSTOTAL_API_KEY`) is set; a free
VirusTotal account's key works. The free public API allows 4 lookups a minute,
500 a day and 15.5K a month, and is for non-commercial use only: fine for this
fan server, but don't use the key in any business workflow or commercial
product. Links in messages moderation leaves up (new or
edited) are then checked in the background, never delaying chat: looked up
(`GET /urls/{id}`), submitted for a new analysis when VirusTotal doesn't know
them, or its clean result is over `rescan_clean_after_hours` (24) old (a site
can turn malicious after its first scan; skipped when fewer than 50 of the
day's requests are left). VirusTotal's flagging result is acted on however old
(no request beyond the lookup), unless `rescan_flagged_after_days` (0 = never)
is set: one older than that is analysed anew, and acted on only if that
analysis flags it too. A link flagged by at least `threshold` engines
(malicious + suspicious; 10, the "10" of VirusTotal's "10/94"), and, if set, has at least
`min_malicious` (0 = off) engines saying "malicious", is acted on, per poster
(bots skipped; staff only reported, see below): posted clickable first, or within 10 minutes of
the first post (a spam wave), quarantines (messages deleted, security alert
with the score `31/94` and the link defanged); quoted where no one can click it
(in a code span or block, or defanged: `hxxps://`, `evil[.]com`, `evil(dot)com`)
or reposted later, it is deleted and reported as HIGH instead (a member warning
others shouldn't be quarantined). Known phishing domains get the same quoted
rule. A file uploaded to a message (web page, SVG, PDF, Office document,
program, archive, or no extension; not images or videos) is checked like its
link and counts as clickable; each upload costs the poster's requests, and
its clean result is never cached. Results are cached in the database (clean ones `clean_cache_days`, 1;
malicious ones for good) and one link posted many times is looked up once.
Every link of a message is answered from the cache. A link nested in another
(an open redirect's destination: `google.com/url?q=https://evil.com`, up to 3
layers deep) is checked too, even inside a never-looked-up link.
`member_lookups_per_hour` (10) counts the VirusTotal requests a member's links
cost in a rolling hour: a link the cache can't answer needs one free (its
lookup); its submit and polls count too, as does a deferred link's retry.
Past that the rest are deferred and a LOW report says so (once an hour per member).
`member_requests_per_day` (50) caps a member's requests in a rolling 24 hours
(kept in memory), and at most 20 new links of one message are looked up: a
message with more than 20 new links is deleted with a warning (WARN
`link_flood`; staff: a quiet report), since which links go unchecked would be
the poster's choice; a link another message posted meanwhile is still checked
for that message. A member holds at most 100 deferred links: a new one pushes
out their oldest (a LOW `link_flood` report each time), so a flood of junk
links can't hide a later one. Quarantining or
banning a member drops their deferred and queued links (one someone else
posted too is still checked for them) and deletes the messages of theirs
those leave unchecked (likely more variants of the bad link; staff's kept),
quietly, with one #mod-log line naming the links (defanged); a check already
under way still acts on its posts. The links checked
first are the most telling (new hosts, one per host, the message's first and
last), so decoy links can't hide a bad one. Every link check (VirusTotal,
banned, fake-Discord, program and archive links) reads at most 200 links of
a message and 5 nested in one link, so a message with more (no real one has
that many: decoys pushing a bad link past the cap) is deleted with a warning
(WARN `too_many_links`). Requests stay within
`requests_per_minute` (4), `requests_per_day` (500, per UTC day) and
`requests_per_month` (15500, per UTC calendar month); the defaults are the free
tier's quotas. The day's and month's counts are kept in the database, so a
restart doesn't reset them. A 429 pauses lookups; a spent day or month stops
them until it resets (logged and noted once in #mod-log, saying which quota and
when it resets). VirusTotal refusing the API key (401/403) is noted once in
#mod-log.

No link goes unchecked for being backlogged: a message stays up while its links
wait, and a link that can't be checked now (more than 200 waiting, its poster
over their hourly requests, the quota spent, VirusTotal's 429 pause, or no
verdict) is deferred to the database, one entry per link with every message
that posted it, so a restart doesn't lose it. Deferred links are checked when
there is room again (the queue drained, the member's hour passed, the quota
reset, the pause over), fewest failed attempts first, then oldest; a link without a verdict is retried after
5 minutes, doubling up to 6 hours; one still unchecked after 7 days is given
up (logged, and noted in #mod-log: one line per batch, with jump links to the
messages left up). When a
deferred link is flagged, each message that posted it is fetched again: one
still there is deleted and its poster acted on as above (staff only reported),
one already gone gets a LOW report; the link is banned either way. A message
is judged as it reads when the verdict arrives; a deleted message the link
fixer reposted or replied to isn't gone: the fixer's copy is deleted and the
poster acted on (the fixer's copies of gone or edited-out posts are deleted).
A flagged redirect destination is reported as "inside another link". The log
names the links (defanged) in every line about a message's links: queued,
skipped, cached, deferred, verdicts and actions. Common
sites (Discord, YouTube, every major social network (X/Twitter, Bluesky,
Threads, Facebook, Instagram, TikTok, Reddit, Mastodon, ...), Twitch, Imgur,
Streamable, Tenor, Giphy; embed fixers like fxtwitter/vxtwitter and their
aliases, kkinstagram, vxtiktok, bskx, rxddit; first-party hockey: nhl.com and every NHL club's own
domain, the PWHL, AHL, ECHL, CHL leagues, IIHF, Hockey Canada, USA Hockey;
hockey and news sites like TSN,
Sportsnet, ESPN, The Athletic, Daily Faceoff, PuckPedia, CBC, the BBC,
Wikipedia, the link fixer's proxies; of Google only `google.com`,
`www.`, `news.` and `maps.google.com`, as its other subdomains (docs, sites,
drive, forms) serve anyone's pages; of Tumblr only `tumblr.com` and `www.`,
not the blogs) and `skip_domains` are never looked up. Sites that serve
anyone's files are looked up for those files only: GitHub's pages and
repositories are skipped, but not release downloads, raw files, source
archives or issue attachments (`/releases/download/`,
`/releases/latest/download/`, `/raw/`, `/archive/`,
`?raw=`, `/files/`, `/user-attachments/`), nor gist, raw.githubusercontent.com
and GitHub's other subdomains; Discord's CDN (cdn.discordapp.com,
media.discordapp.net) is skipped for images and videos, but a program,
archive, document, PDF, web page or file without an extension there is looked
up. A Discord CDN link's signature (`?ex=&is=&hm=`, new each time Discord
hands the link out) is dropped, so one file posted with different signatures is
one link: checked, deduped and banned once. VirusTotal is still asked about
the latest signed link posted (Discord serves the file to no other, and a
signed one only ~24 h): a file whose signed link expired before its check ran
is given up (logged and noted in #mod-log the same way), and a clean result for a Discord file is never cached
(VirusTotal may have got an error page), only a flagging one.

Banned links (`/links`, server mods): a link VirusTotal flags, or one a
moderator adds with `/links add`, is banned, and a banned link is acted on
without asking VirusTotal again: posted clickable (with `https://`, `<...>`
or a masked link) it is quarantined; quoted (in code or defanged) or only
named (`evil.com` with no `https://`), deleted and reported with a short
mute, never a quarantine. A host that only appears inside another link's
path or query (`https://ok.com/?u=evil.com`) doesn't count, unless it is a
redirect's destination (`?url=`/`?u=` anywhere, `?q=` on `/url` or `/redirect`,
or after `/amp/s/`) written as a link (`evil.com/login` or with a scheme):
that is treated as HIGH. A VirusTotal ban
is that exact link only, unless VirusTotal flagged a site's front page
(`https://evil.com/`); a moderator's ban covers the link's whole site and its
subdomains (`www.` dropped) unless `whole_site:False`. Shared hosting where
anyone can publish (GitHub/GitLab Pages, Vercel, Netlify, Google
Sites/Docs/Drive, Dropbox, OneDrive, S3, MediaFire, MEGA, pastebins, file
drops, site builders, Medium, Telegram, link shorteners like bit.ly, GitHub,
Discord's CDN, ... and every never-looked-up site above) is never banned as a
whole.
Links are matched however they are spelt (percent-encoded, fullwidth dots,
lookalike letters, invisible characters such as zero-width spaces or
variation selectors in the host). `/links list` shows the bans (defanged); `/links
remove` takes a link or a whole site (`evil.com`), forgets VirusTotal's
cached result for it and allows it for good: it isn't looked up or banned by
VirusTotal again (a check already under way only files a quiet report) until
a moderator bans it with `/links add`. `/links list allowed:True` shows
the unbanned links. Every change goes to #mod-log.

Staff (moderators, administrators, the owner) skip every other check, but
their links are still checked against the banned links and for fake Discord
links (at once) and on VirusTotal. A staff link that is banned, fake or
flagged is never deleted, muted or quarantined: it only gets a quiet report in
#mod-reports ("staff posted a banned link: ..." / "staff link pretends to be
Discord: ..." / "staff link flagged by VirusTotal 14/94: ...", defanged,
with a jump link; no DM, no ping). A flagged link is still banned whoever
posted it. Bots are never checked.

### Fake Discord links

Links pretending to be Discord's are caught by rules, no list needed
(`vezina/moderation/impersonation.py`): Discord's own domain inside a longer
host (`discord.gg.xyz.cc`, `discordapp.com-gift.ru`), a misspelt name
(`dlscord.com`, `disc0rd.gift`, `discrod.com`, `discord-app.com`, or
`discord.ru` on a foreign ending), or "discord" beside a bait word like nitro,
gift, free or login (`discord-nitro.com`, `freediscordnitro.xyz`). Lookalike
letters from other alphabets are read as the Latin ones. Like a banned link:
clickable, the poster is quarantined; quoted, defanged or named without
`https://`, deleted and reported with a short mute; a staff member's is only
reported. Discord's own domains (discord.com, discord.gg, discordapp.com,
dis.gd, ...) and well-known Discord sites (top.gg, disboard.org, discord.me,
discords.com, discord.js.org, ...) never count; `[moderation]
discord_lookalike_allow = ["example.com"]` adds more (subdomains included).
Ordinary words close to "discord" (record, accord, disco, discard) and
compound names without bait (discordia.org, mydiscord.com) aren't flagged.

## Development

```bash
uv run pytest -q
uv run ruff format . && uv run ruff check .
uv run pyright
uv lock --check                        # uv.lock matches pyproject.toml
uv run python scripts/commands_yml.py  # rewrite commands.yml after changing a command
uv sync --extra logos && uv run python scripts/fetch_logos.py   # regenerate data/logos (footylogos.com SVGs)
```

Logic lives in pure packages under `src/vezina/` and is unit-tested without
Discord; `src/vezina/cogs/` is the thin Discord layer (auto-loaded). Tests use
shared Discord fakes (`tests/fakes.py`) and recorded API responses in
`tests/fixtures/` (`tests/data.py`); a test fails while `commands.yml` is stale.
Work is tracked with `bd` (beads); see `AGENTS.md`.

### Debug mode (test servers only)

`[bot] debug = true` in `config.toml` registers `/debug wipe-user`,
`/debug give-points`, `/debug settle-example` and `/gamesim` (moderators), and
with `[parlays] enabled = true` puts three example games on offer; off (the
default), none of it exists at all.
`/debug wipe-user user` (a member, or a pasted user ID) deletes every row the database holds about that
user, as if they had never joined: profile (minor status, gender, team),
moderation reports, stocks game and bets (open ones too), swear jar
counts, link-fixer posts, `#boarding` reactions, `/updates` subscriptions, nominations of them and votes
(open ones too; an open one they only made is someone else's election and is
kept until it closes), GIF proposals (pending ones too), team moderator seats, mutes,
exile, quarantine and their messages waiting on a deferred link check (with
checks only they posted). Where they are only the moderator who handled (or
the member charged for) someone else's row (exile additions, link bans and allows, deferred link checks), that column is cleared
and the row kept. First it undoes what those rows hold in Discord: team
moderator role and overwrites, team and `/skrum` mute overwrites, a
quarantine's timeout; anything Discord refuses is listed in the reply. A
member still in the server then loses every role the bot manages and gets
`Unverified`, back at the start of onboarding. The reply lists the tables it
cleared; `#mod-log` gets a line, and the moderation journal gets a new entry
(nothing in it is rewritten or removed).

`/debug give-points member amount` adds points to a member's cash (a negative
amount takes them away, never below 0). The reply
is private; `#mod-log` gets a line.

The example games (debug and betting on) are **EXAMPLE @ DEBUG**, **SAMPLE @
DEMO** and **MOCK @ DRILL** (made-up teams, so every title and pick says it's
an example), always starting 2 to 3, 3 to 4 and 4 to 5 hours from now, so
they never start on their own, and a parlay across games can always be built.
Each has a moneyline, puck line, total and player props (the bets of `[odds]
prop_markets`, for four made-up players a team) at fixed odds, and goes
through the normal path: `/odds`, `/props`, `/bet`, the bet page and placing
(re-pricing and every rule) all see them, with no odds API call, credit or
cached row (nor do they make the real games' odds count as fresh). The NHL
settlement never touches their bets (debug off, they stay open until
`/bet-void`). `/debug settle-example away_score home_score [props] [game]`
settles the open legs of every example game (the default) or of the `game`
picked, each with that final score, and their player bets all won (`all`),
all lost (`none`) or each at random (`random`, the default); the bets then
settle as usual (payouts, public slips edited, DMs) and `#mod-log` gets a
line. A bet placed on them after that waits for the next `/debug
settle-example`.

## Dev-guild verification checklist

- [ ] `/setup` twice: the second run reports "already up to date" plus only step lines.
- [ ] Alt account joins, sees only `#welcome`, `#announcements`, `#rules`; completes onboarding, lands in `#team-select`.
- [ ] Before onboarding, the alt runs a user-installed app's command in `#rules`; after it, in `#standings`: both replies say "Only you can see this".
- [ ] React with a team emoji: role granted, team category visible; switching teams swaps it.
- [ ] Server Settings → AutoMod: **Block Mention Spam** is on (team roles are mentionable).
- [ ] Post a known phishing domain from the alt: timed out, message deleted, `@Moderator` ping in `#mod-reports`; "Unmute" works.
- [ ] Post a mild report-list word: report without ping.
- [ ] From the alt, attach a `.zip` (or a renamed program as `cat.png`): timed out 28 days, deleted, "Security alert" ping, then an evidence ZIP that opens with `infected`; Unmute on the report ends the quarantine.
- [ ] Today's game opens by itself `open_before_minutes` before puck drop: a text channel (no voice channel), pre-game webhook post; live events appear during the game; archived `archive_after_minutes` after final.
- [ ] `/skrum member1:@alt` in `#hockey-general`: alt's recent messages appear in `#skrum` under its name/avatar, alt is pinged there and can't post in `#hockey-general` until the mute ends.
- [ ] With `[links] enabled = true`: post an x.com status link with `?s=20`: reposted as "name (fixed link)" with an fxtwitter.com link; "Delete fixed link" on it works for the poster only (and mods).
- [ ] `/nominate`, poll closes at midnight ET ending the next day; new team mod can `/team mute` in that category only.
- [ ] `/teamgif set goal <url>` → ✅ in `#mod-approvals` → next goal uses that GIF.
- [ ] As a plain member, only the Everyone commands show; as a team mod, `/team` and `/teamgif` show only in their category.
- [ ] `/feed add` a team feed; new entries appear in that team's `-feed` channel.
- [ ] As a moderator, post in `#news` mentioning the `@Toronto Maple Leafs` role, with `@Bruins` typed as text: forwarded once to `#maple-leafs-feed`, not to `#bruins-feed`; editing it forwards nothing more; deleting it deletes the forward.
- [ ] `/setup`: `freaks-1` and `freaks-2` are hidden from a member without `OG Blackjack` and open (see and join) with it; the other voice channels stay open to everyone.
- [ ] `/cutover plan` then `run confirm:True` on a copy of the old server: mapped channels keep history in place, the rest stay where they were (clashing names as `#old-<name>`), `/setup` second run is a no-op.
- [ ] Delete a message, time someone out by hand: both show in `#mod-log` within seconds and in `modlog.jsonl`.
- [ ] `/feedback` from the alt: `#feedback` shows the text, with no name.
- [ ] `/report` the main account from the alt with a message holding a link: `#mod-reports` shows both, the channel's latest-message link and the link defanged, pinging no one; a 4th report within 10 minutes is refused; `/report` yourself is refused.
- [ ] Type `!period` in a game channel (the period embed as a reply, no ping), `!bal hi` (your balance by DM, "Sent you your balance by DM." in the channel; with DMs closed, the pointer to `/balance`), `!bet` (the button opens the clicker's own slip, also from the alt), `!allin` ("Deprecated command, please use /bet"), then `!report` at once (ignored: 15 s per member).
- [ ] `/exile add` the alt, rejoin with it: sees only `#exile`; `/stocks` refused, `/feedback` works.
- [ ] `/post announcement` twice after editing the file: messages edited in place.
