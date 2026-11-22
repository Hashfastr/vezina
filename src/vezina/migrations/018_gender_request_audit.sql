-- B18: keep the member's reason and who handled each gender change request.
ALTER TABLE gender_requests ADD COLUMN reason TEXT;
ALTER TABLE gender_requests ADD COLUMN handled_by INTEGER;
ALTER TABLE gender_requests ADD COLUMN handled_at TEXT;
