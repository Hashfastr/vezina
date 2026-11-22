-- Post-game summary (three stars + goalies) is posted once per game.
ALTER TABLE games ADD COLUMN summary_posted INTEGER NOT NULL DEFAULT 0;
