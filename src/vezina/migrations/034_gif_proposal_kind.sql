-- A proposal either sets a new GIF ('set', every proposal so far) or, made by a
-- team moderator, resets the team's GIF to the default ('reset', no file).
ALTER TABLE gif_proposals ADD COLUMN kind TEXT NOT NULL DEFAULT 'set';
