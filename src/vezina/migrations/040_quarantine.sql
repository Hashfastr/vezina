-- Members quarantined by auto-moderation (SECURITY: hacked account, malware).
-- While a row exists the bot keeps renewing their Discord timeout (28 days at
-- most) so the mute never lapses. A report's Unmute or Ban deletes the row, so
-- does a moderator removing the timeout by hand. Kept after they leave: a
-- rejoin is quarantined again.
CREATE TABLE quarantined_members (
    user_id   INTEGER PRIMARY KEY,
    report_id INTEGER,            -- mod_reports.id (may be purged later)
    since     TEXT NOT NULL
);
