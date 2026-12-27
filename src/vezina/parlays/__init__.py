"""Parlays and straight bets, paid in the stocks game's points (epic vezina-dp1).

A member stakes stocks cash (stock_accounts.cash, the one wallet) on a slip of
1..max_legs legs, one per NHL game, before those games start. One leg is a
straight bet, two or more a parlay. Each leg's odds are locked at placement.
A same game parlay (vezina-nna) takes 2 or more legs on one game instead, its
odds trimmed by [parlays] same_game_factor for each leg after the first.
A leg backs a game market (moneyline, puck line, total) or a player prop
(vezina-bra: a player's stat over/under a line, or him scoring).

- `rules`: pure (no Discord or database I/O): markets and selections, integer
  odds math (odds_milli: decimal odds in thousandths), slip validation, leg
  grading from a final score and the slip's result from its legs' grades.
- `store`: the main database's parlays and parlay_legs tables: placing
  (debits the wallet), grading legs, settling (pays the wallet, once),
  moderator voids, and the member/leaderboard queries.
- `settlement` (pure): a game's result from the NHL landing and each leg's
  grade (final, postponed, or void after void_after_hours); a prop's from the
  official player stats (boxscore and scoring summary).
- `view`: the slip embed (leg marks, result), the settlement DM's text and
  the /parlay bet panel's embed.
- `offers` (pure): the cached odds as what a member can bet on, the leg
  options' autocomplete and their compact keys, the odds board's lines.
- `slip` (pure): the /parlay bet panel's bet slip (vezina-90e): its menus
  (game, bet type, side; Player bets: team, player, bet), the legs as last
  priced, and taking back what placing found (a leg gone, a price moved).

cogs.parlays runs the odds refreshes, settles bets when games end and has
the commands (/parlay ..., /balance).

Odds come from the separate odds cache (vezina.odds); a placed leg keeps its
own copy of the price, so the cache can be thrown away.
"""
