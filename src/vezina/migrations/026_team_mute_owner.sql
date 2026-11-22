-- Team mutes imposed by a server moderator can't be lifted by team moderators.
ALTER TABLE team_mutes ADD COLUMN by_server_mod INTEGER NOT NULL DEFAULT 0;
