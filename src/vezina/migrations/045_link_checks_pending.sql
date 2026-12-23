-- VirusTotal checks that couldn't run yet (vezina.moderation.virustotal): the
-- queue was full, the poster over member_lookups_per_hour, the quota spent,
-- VirusTotal pausing us (429) or a check without a verdict. One row per URL,
-- retried from next_try_at, oldest (created_at) first; given up 7 days after
-- created_at. charge_member: the member whose hourly lookups the check still
-- has to spend (NULL once spent). Times are ISO 8601, UTC.
CREATE TABLE link_checks_pending (
    url           TEXT PRIMARY KEY,
    created_at    TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    next_try_at   TEXT NOT NULL,
    charge_member INTEGER
);
CREATE INDEX link_checks_pending_next_try ON link_checks_pending (next_try_at);

-- The messages that posted a deferred URL, acted on when it is flagged
-- (fetched again: deleted if still there). staff: posted by a moderator.
CREATE TABLE link_check_posts (
    url        TEXT NOT NULL REFERENCES link_checks_pending (url) ON DELETE CASCADE,
    guild_id   INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    author_id  INTEGER NOT NULL,
    posted_at  TEXT NOT NULL,
    staff      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (url, message_id)
);
