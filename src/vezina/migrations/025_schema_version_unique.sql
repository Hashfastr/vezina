-- One row per applied migration.
CREATE UNIQUE INDEX IF NOT EXISTS schema_version_version ON schema_version (version);
