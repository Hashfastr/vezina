-- A deferred check of a Discord attachment (vezina.moderation.virustotal)
-- keeps the latest signed link posted for it: `url` is the file's unsigned
-- link, which Discord serves no file to, so VirusTotal is asked about this one.
-- NULL for every other link (and rows deferred before this migration).
ALTER TABLE link_checks_pending ADD COLUMN signed_url TEXT;
