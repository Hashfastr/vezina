-- Lookups that run on every guild reaction or message delete: a team GIF
-- proposal by its #mod-approvals post (teamgifs.store), a gender request by its
-- post (onboarding.requests), a nomination by its poll (teammods.store); and a
-- quarantine or ban sweeping the member's deferred link posts
-- (moderation.virustotal). Indexed instead of scanning the tables.
CREATE INDEX gif_proposals_approval_message ON gif_proposals (approval_message_id);
CREATE INDEX gender_requests_message ON gender_requests (message_id);
CREATE INDEX nominations_message ON nominations (message_id);
CREATE INDEX link_check_posts_author ON link_check_posts (author_id);
