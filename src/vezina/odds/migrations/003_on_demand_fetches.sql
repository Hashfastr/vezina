-- [odds] on_demand_credits_per_day (vezina-gcm.4): a game markets call made
-- on a member's request (OddsService.refresh on demand: /odds, /bet, the bet
-- page, placing), not on schedule; 1 = on demand.
ALTER TABLE odds_fetches ADD COLUMN on_demand INTEGER NOT NULL DEFAULT 0;
