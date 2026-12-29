-- The forwards (Discord's Forward) cogs.feeds made of a #news-feed post into
-- team feed channels, so they are deleted with the post. Rows are pruned once
-- the post is old (cogs.feeds FORWARDS_KEPT_DAYS).
CREATE TABLE news_feed_forwards (
    message_id  INTEGER PRIMARY KEY,  -- the forward, in a team feed channel
    original_id INTEGER NOT NULL,     -- the #news-feed post it forwards
    channel_id  INTEGER NOT NULL      -- where message_id is
);
CREATE INDEX news_feed_forwards_original ON news_feed_forwards (original_id);
