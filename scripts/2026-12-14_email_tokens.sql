-- Email verification tokens (FR-01).
--
-- Run in the Supabase SQL editor. Idempotent.
--
-- Only the SHA-256 hash of each token is stored, never the token itself, so a
-- database dump cannot be used to verify accounts.

CREATE TABLE IF NOT EXISTS email_verification_tokens (
    id          UUID PRIMARY KEY,
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash  VARCHAR(64) NOT NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Lookup is always by hash when a link is opened.
CREATE UNIQUE INDEX IF NOT EXISTS uq_email_token_hash
    ON email_verification_tokens (token_hash);

-- Revoking a user's outstanding tokens is a per-user scan.
CREATE INDEX IF NOT EXISTS ix_email_token_user
    ON email_verification_tokens (user_id);
