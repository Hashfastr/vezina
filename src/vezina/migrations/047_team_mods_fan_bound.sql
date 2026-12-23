-- A team moderator is fan-bound (1: elected, or appointed for the team whose
-- role they hold) or cross-team (0: a server moderator appointed them for a team
-- whose role they don't hold). Fan-bound mods are revoked when they drop the
-- team role; cross-team mods keep the team through team-role changes (team roles
-- are one per member), so one member can moderate several teams. Both are still
-- revoked on leave, exile and /teammod remove (vezina.cogs.teammods).
ALTER TABLE team_mods ADD COLUMN fan_bound INTEGER NOT NULL DEFAULT 1;
