-- Swear jar per-message counts (vezina.swearjar.store): what each counted
-- message added to swear_counts, so a message is counted once (live counting
-- and the /cutover swears backfill overlap) and its counts are taken back when
-- it is deleted. swear_counts holds their sums per (user_id, term).
-- Personal data: deleted by vezina.privacy.purge_departed.
CREATE TABLE swear_messages (
    message_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    term       TEXT    NOT NULL,
    count      INTEGER NOT NULL CHECK (count > 0),
    at         TEXT    NOT NULL,
    PRIMARY KEY (message_id, term)
);

-- the privacy purge deletes by member
CREATE INDEX swear_messages_user ON swear_messages (user_id);

-- counts made before this table (pre-release testing only) can be neither
-- deduplicated nor taken back: /cutover swears counts those messages again
DELETE FROM swear_counts;
