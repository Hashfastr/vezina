-- Swear jar (vezina.swearjar): how many times each member used each
-- profanity.txt term in messages moderation left up; a member's total is the
-- sum of their rows. last_at: when the term was last counted for them.
-- Personal data: deleted by vezina.privacy.purge_departed.
CREATE TABLE swear_counts (
    user_id INTEGER NOT NULL,
    term    TEXT    NOT NULL,
    count   INTEGER NOT NULL CHECK (count > 0),
    last_at TEXT    NOT NULL,
    PRIMARY KEY (user_id, term)
);

-- the per-word boards (/swearjar leaders word) select by term
CREATE INDEX swear_counts_term ON swear_counts (term);
