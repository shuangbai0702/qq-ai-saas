-- All existing and future registration invitations are permanent.
-- Redemption counts, revocations and account entitlements stay unchanged.
ALTER TABLE invitations DROP COLUMN expires_at;
