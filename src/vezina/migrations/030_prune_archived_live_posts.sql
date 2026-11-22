-- Backfill: games archived before mark_archived dropped their live_posts and
-- last topic (kv 'topic:<game_id>') still have them; their webhook is gone.
DELETE FROM live_posts
WHERE game_id IN (SELECT game_id FROM games WHERE state = 'archived');

DELETE FROM kv
WHERE key IN (SELECT 'topic:' || game_id FROM games WHERE state = 'archived');
