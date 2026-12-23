-- Links a moderator unbanned (/linkban remove, vezina.moderation.linkbans):
-- VirusTotal never bans them again and they aren't looked up there. url is the
-- normalised URL (unmask.extract_urls), "https://host/" for a whole site;
-- host_wide = 1 allows every link on host and its subdomains. /linkban add
-- drops the entries the new ban contradicts.
CREATE TABLE link_allows (
    url        TEXT PRIMARY KEY,
    host       TEXT NOT NULL,
    host_wide  INTEGER NOT NULL DEFAULT 0,
    allowed_by INTEGER,
    allowed_at TEXT NOT NULL
);
