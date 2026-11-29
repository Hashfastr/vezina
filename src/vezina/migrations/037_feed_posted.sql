-- Headlines recently posted per channel. NHL.com publishes most game recaps
-- twice (the team's site and league-wide: different ids and links, the same
-- headline), and several feeds can post to one channel: an entry whose
-- headline the channel showed within the dedupe window is not posted again.
CREATE TABLE feed_posted (
    channel_id INTEGER NOT NULL,
    title_key  TEXT NOT NULL,
    posted_at  TEXT NOT NULL,
    PRIMARY KEY (channel_id, title_key)
);
