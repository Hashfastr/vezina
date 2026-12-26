"""NHL betting odds, cached in their own SQLite file (epic vezina-dp1).

The odds API is paid per call, so every fetched price is kept in a separate
database (`bot.odds_db`, [odds] cache_path, default odds.sqlite3 beside the
main database) with its own migrations (vezina/odds/migrations). It is a
disposable cache: deleting the file loses nothing but quota, and it is not
part of the backups. Bets copy the price they lock into the main database
(vezina.parlays.store) and never read it back from here.

- `cache`: the cache's path and its store: save one fetch (events, prices and
  the quota ledger row, provider-neutral), latest prices of games not started,
  the newest fetch, quota used this month, pruning of past events.
- `providers`: the provider interface (fetch -> neutral rows + usage), market
  validation and matching events to NHL games; `nhl_feed` (the NHL's free
  partner feed, the default) and `the_odds_api` (metered, keyed) implement it.
- `schedule` (pure): when a refresh is due (game days only) and the budget.
- `service`: OddsService, the scheduled and on-demand refreshes, the fallback,
  the quota guard and the moderator status (used by cogs.parlays).

Markets and sides use vezina.parlays.rules' names (MONEYLINE, PUCKLINE, TOTAL;
a team abbrev or OVER/UNDER); odds are integer thousandths (odds_milli).
"""
