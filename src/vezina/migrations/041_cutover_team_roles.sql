-- /cutover map-role: an existing role /setup renames to a Vezina team role
-- (vezina.cutover.team_roles), keeping its members.
CREATE TABLE cutover_team_roles (
    role_id INTEGER PRIMARY KEY,
    team    TEXT NOT NULL UNIQUE
);
