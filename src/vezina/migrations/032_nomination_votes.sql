-- Team-mod elections vote with buttons recorded here instead of ✅/❌ reactions:
-- team moderators hold manage_messages in their category, so they could remove
-- reactions from (or delete) a poll. vote_buttons marks polls that use this
-- table; older open polls keep counting reactions until they close.
CREATE TABLE nomination_votes (
    nomination_id INTEGER NOT NULL REFERENCES nominations (id) ON DELETE CASCADE,
    user_id       INTEGER NOT NULL,
    approve       INTEGER NOT NULL CHECK (approve IN (0, 1)),
    voted_at      TEXT NOT NULL,
    PRIMARY KEY (nomination_id, user_id)
);
ALTER TABLE nominations ADD COLUMN vote_buttons INTEGER NOT NULL DEFAULT 0;
