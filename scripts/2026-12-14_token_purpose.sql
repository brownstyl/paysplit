-- Add the `purpose` discriminator to email_verification_tokens.
--
-- The table now backs both email verification and password reset. They share
-- lifecycle and security properties, and two near-identical tables would drift.
--
-- Run in the Supabase SQL editor. Idempotent.
--
-- Defaults existing rows to 'verify_email', which is what they are: every row
-- predating this change was issued for verification.

ALTER TABLE email_verification_tokens
    ADD COLUMN IF NOT EXISTS purpose VARCHAR(20) NOT NULL DEFAULT 'verify_email';

-- Lookups filter on purpose, so it belongs in the index alongside user_id.
CREATE INDEX IF NOT EXISTS ix_email_token_user_purpose
    ON email_verification_tokens (user_id, purpose);

-- Optional: drop the now-redundant single-column index once the composite one
-- exists. Left in place deliberately - a redundant index costs writes, but
-- dropping one on a live demo database buys nothing today.
-- DROP INDEX IF EXISTS ix_email_token_user;
