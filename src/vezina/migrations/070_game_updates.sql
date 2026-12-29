-- /updates (cogs.game_updates): members who get a game's live posts by DM.
-- A row goes when the member runs /updates again, when the game's final post
-- has been sent, when the game is archived, or when the member can't be
-- DMed (DMs closed, or no longer in the server).
CREATE TABLE game_updates (
    game_id    INTEGER NOT NULL,  -- games.game_id
    user_id    INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (game_id, user_id)
);
CREATE INDEX game_updates_user ON game_updates (user_id);
