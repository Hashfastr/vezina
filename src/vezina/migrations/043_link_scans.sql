-- VirusTotal results for links members posted (vezina.moderation.virustotal),
-- keyed by the normalised URL. Engine counts from the last analysis; a clean
-- result is trusted for [virustotal] clean_cache_days, a malicious one for good.
CREATE TABLE link_scans (
    url        TEXT PRIMARY KEY,
    malicious  INTEGER NOT NULL,
    suspicious INTEGER NOT NULL,
    harmless   INTEGER NOT NULL,
    undetected INTEGER NOT NULL,
    checked_at TEXT NOT NULL
);
