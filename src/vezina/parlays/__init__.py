"""Bets on NHL games (game bets, player bets, parlays), paid in the stocks
game's points (epic vezina-dp1).

A member stakes stocks cash (stock_accounts.cash, the one wallet) on a slip of
1..max_legs legs, one per NHL game, before those games start. One leg is a
game bet (a player bet when it is a prop), two or more a parlay. Each leg's
odds are locked at placement.
A same game parlay (vezina-nna) takes 2 or more legs on one game instead, its
odds trimmed by [parlays] same_game_factor for each leg after the first.
A leg backs a game market (moneyline, puck line, total) or a player prop
(vezina-bra: a player's stat over/under a line, or him scoring).

- `rules`: pure (no Discord or database I/O): markets and selections, integer
  odds math (odds_milli: decimal odds in thousandths), slip validation, leg
  grading from a final score and the slip's result from its legs' grades.
- `store`: the main database's parlays and parlay_legs tables: placing
  (debits the wallet), grading legs, settling (pays the wallet, once),
  moderator voids, the members' queries (lists, record, profits), and the
  queue of public bets' outcome posts (parlay_outcome_posts, vezina-b4q).
- `settlement` (pure): a game's result from the NHL landing and each leg's
  grade (final, postponed, or void after void_after_hours); a prop's from the
  official player stats (boxscore and scoring summary).
- `view`: the slip embed (leg marks, result), the settlement DM's text, a
  public bet's outcome post and the /bet panel's embed.
- `offers` (pure): the cached odds as what a member can bet on, their
  compact keys (the menus' and the bet page's values), the odds board's lines.
- `slip` (pure): the /bet panel's bet slip (vezina-90e): its menus (where
  to add, game, bet type, side; Player bets: team, player, bet), the legs as last
  priced, and taking back what placing found (a leg gone, a price moved).
- `tree` (pure): the slip's rules on its legs alone, shared by the /bet
  panel and the bet page (vezina-ojs): its kind, what one more leg may be,
  the legs a placing refuses, and its price leg by leg (running cashout).
- `draft` (pure): `Draft`, a slip's lasting state (legs as offer keys, stake,
  audience) as one JSON-able value: what a bet link keeps and placing places.
- `placing`: placing a slip (cooldown, onboarding, re-pricing, every rule,
  store.place, journal, a public bet's slip posted through a callback) and
  what the slip's menus list, for the panel and the page alike.
- `example`: the debug example games (vezina-vx5, vezina-8jl, [bot] debug
  only): their fixed odds offered through ExampleOdds (an OddsService), and
  their results and player stats for /debug settle-example.
- `stars` (pure): the daily Three Stars in #the-books (vezina-6bg): which
  betting day a bet belongs to, when a day is due, its stars and the post.

cogs.parlays runs the odds refreshes, settles bets when games end, posts
the Three Stars and has
the betting commands (/bet, /bets, /odds, /props, /bet-history, /bet-void,
/bet-status) and /balance; /leaderboard is the stocks cog's.

Odds come from the separate odds cache (vezina.odds); a placed leg keeps its
own copy of the price, so the cache can be thrown away.
"""
