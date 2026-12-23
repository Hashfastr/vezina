-- Banned links (vezina.moderation.linkbans): flagged by VirusTotal or added by
-- a moderator (/linkban). url is the normalised URL (unmask.extract_urls);
-- host_wide = 1 bans every link on host and its subdomains too (not on shared
-- hosting, where only the exact URL is banned). score is VirusTotal's "14/94".
CREATE TABLE link_bans (
    url       TEXT PRIMARY KEY,
    host      TEXT NOT NULL,
    source    TEXT NOT NULL CHECK (source IN ('virustotal', 'moderator')),
    score     TEXT,
    banned_by INTEGER,
    banned_at TEXT NOT NULL,
    host_wide INTEGER NOT NULL DEFAULT 0
);
