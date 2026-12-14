-- In-app notifications and per-event email preferences (FR-24).
--
-- Run in the Supabase SQL editor. Idempotent.
--
-- Preferences store only opt-OUTS: no row means email is enabled. That keeps
-- the table small and means a user who never visited settings still gets the
-- mandatory notices.

CREATE TABLE IF NOT EXISTS notifications (
    id         UUID PRIMARY KEY,
    user_id    UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event      VARCHAR(50) NOT NULL,
    title      VARCHAR(200) NOT NULL,
    body       TEXT NOT NULL,
    read_at    TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_notifications_user_created
    ON notifications (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS notification_preferences (
    id            UUID PRIMARY KEY,
    user_id       UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event         VARCHAR(50) NOT NULL,
    email_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    CONSTRAINT uq_notification_pref_user_event UNIQUE (user_id, event)
);

CREATE INDEX IF NOT EXISTS ix_notification_pref_user
    ON notification_preferences (user_id);
