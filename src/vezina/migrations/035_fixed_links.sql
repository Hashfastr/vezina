-- Messages the link fixer posted (a webhook repost as the author, or a reply
-- with the fixed links), so the author can delete them and moderation can
-- remove them along with the original.
CREATE TABLE fixed_links (
    message_id  INTEGER PRIMARY KEY,  -- the bot's / webhook's message
    original_id INTEGER NOT NULL,     -- the member's message it fixed
    channel_id  INTEGER NOT NULL,     -- where message_id is (a thread's own id)
    author_id   INTEGER NOT NULL,     -- the member who posted the original
    created_at  TEXT NOT NULL
);
CREATE INDEX fixed_links_original ON fixed_links (original_id);
CREATE INDEX fixed_links_author ON fixed_links (author_id);
