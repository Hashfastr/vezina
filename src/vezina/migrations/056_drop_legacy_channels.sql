-- legacy_channels (038) recorded the old channels /cutover hid in Legacy before
-- 2026-12-14. Nothing has read or written it since, and it was empty on production.
DROP TABLE IF EXISTS legacy_channels;
