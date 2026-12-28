-- Betting days whose Three Stars are done (vezina-6bg): a day (the Eastern
-- date of a bet's last leg's game) gets one post in #the-books, so a
-- restart never posts it again. message is the post's "channel_id:message_id",
-- NULL when the day had no star to post (nobody won, or no bets).
CREATE TABLE three_stars_days (
    day       TEXT PRIMARY KEY,  -- YYYY-MM-DD, Eastern
    posted_at TEXT NOT NULL,
    message   TEXT
);
