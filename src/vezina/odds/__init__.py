"""NHL betting odds, cached in their own SQLite file (epic vezina-dp1).

The odds API is paid per call, so every fetched price is kept in a separate
database (`bot.odds_db`, [odds] cache_path, default odds.sqlite3 beside the
main database; opened only with [parlays] enabled) with its own migrations
(vezina/odds/migrations). It is a disposable cache: deleting the file loses
nothing but quota, and it is not part of the backups. Bets copy the price they
lock into the main database (vezina.parlays.store) and never read it back from
here.

- `cache`: the cache's path and its store: save one fetch (events, prices or
  player props, and the quota ledger row, provider-neutral), latest prices
  and props of games not started, the newest fetch, quota used this month,
  pruning of past events.
- `players` (pure): a bookmaker's player names matched to NHL players, for
  player props (vezina-bra).
- `providers`: the provider interface (fetch -> neutral rows + usage), market
  validation and matching events to NHL games; `nhl_feed` (the NHL's free
  partner feed, the default) and `the_odds_api` (metered, keyed) implement it.
- `schedule` (pure): when a refresh is due (game days only) and the budget.
- `service`: OddsService, the scheduled and on-demand refreshes, the fallback,
  the quota guard and the moderator status (used by cogs.parlays); player
  props fetched one game at a time on request, within their own allowance.

Markets and sides use vezina.parlays.rules' names (MONEYLINE, PUCKLINE, TOTAL
and the PROP_MARKETS; a team abbrev, OVER/UNDER or YES/NO); odds are integer
thousandths (odds_milli).
"""
