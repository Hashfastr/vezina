-- /gender-request is gone: moderators give the gender roles by hand
-- (cogs.onboarding stores the gender a hand-given role shows), so the
-- request posts and their audit trail have nothing left to read them
DROP INDEX IF EXISTS gender_requests_message;
DROP INDEX IF EXISTS gender_requests_one_pending;
DROP TABLE gender_requests;
