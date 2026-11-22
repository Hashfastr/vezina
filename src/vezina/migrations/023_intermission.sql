-- Intermission countdown shown in the game voice channel status.
ALTER TABLE games ADD COLUMN intermission_period INTEGER;
ALTER TABLE games ADD COLUMN intermission_ends TEXT;
