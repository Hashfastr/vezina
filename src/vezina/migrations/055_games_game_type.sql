-- The NHL gameType of a tracked game (1 preseason, 2 regular season, 3 playoffs),
-- from the schedule (vezina.nhl.models.ScheduledGame.game_type). The stocks game
-- ignores games the standings never count (cogs.stocks.started_games).
-- NULL: not known yet (rows stored before this migration until the schedule
-- lists the game again); treated as a regular-season game.
ALTER TABLE games ADD COLUMN game_type INTEGER;
