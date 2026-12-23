-- Deferred VirusTotal checks (vezina.moderation.virustotal): the due ones are
-- retried oldest (created_at) first, and a member's are counted (at most
-- MEMBER_DEFERRED_MAX) and put off together while they are over their hourly
-- requests. charge_member now names the member whose requests a retry spends
-- (NULL: no one, as for rows deferred before this migration).
CREATE INDEX link_checks_pending_created ON link_checks_pending (created_at);
CREATE INDEX link_checks_pending_member ON link_checks_pending (charge_member);
