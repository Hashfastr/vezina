-- Whether moderators approved this GIF's exact stored bytes (the file attached
-- to the approval message). Every existing row starts unreviewed: links copied
-- by /setup and copies the bot downloaded itself at approval time (before
-- proposals kept their bytes) look the same on disk, so /setup re-reviews all.
ALTER TABLE team_gifs ADD COLUMN reviewed INTEGER NOT NULL DEFAULT 0;
