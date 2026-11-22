-- At most one open nomination per nominee and one pending gender request per
-- user, enforced by the database (the code's check-then-insert could race).
-- Older duplicates, if any, are closed first so the indexes can be created.
UPDATE nominations SET status = 'failed'
WHERE status = 'open'
  AND id NOT IN (SELECT MIN(id) FROM nominations WHERE status = 'open' GROUP BY nominee_id);
CREATE UNIQUE INDEX nominations_one_open ON nominations (nominee_id) WHERE status = 'open';

UPDATE gender_requests SET status = 'failed'
WHERE status = 'pending'
  AND id NOT IN (
    SELECT MIN(id) FROM gender_requests WHERE status = 'pending' GROUP BY user_id
  );
CREATE UNIQUE INDEX gender_requests_one_pending ON gender_requests (user_id)
WHERE status = 'pending';
