-- Wipe all customer data. DESTRUCTIVE AND IRREVERSIBLE.
--
-- For resetting a demo environment between recordings. Never run against a
-- database whose data matters.
--
-- You usually do NOT need this: only `email` is unique on users, so a new
-- account can reuse the same phone number. This is for a genuinely clean slate.
--
-- Order is dictated by foreign keys, not preference:
--   transfers, allocations -> executions -> salary payments
--   rules -> wallets -> accounts -> users
--   ledger entries -> accounts
-- The ledger has no cascading delete on purpose: financial history should never
-- vanish as a side effect of removing its owner.
--
-- Run in the Supabase SQL editor, in ONE execution.

BEGIN;

-- Moves money out of the way first. Children before parents.
DELETE FROM transfers;
DELETE FROM split_allocations;
DELETE FROM split_executions;
DELETE FROM salary_payments;
DELETE FROM split_rules;
DELETE FROM wallets;
DELETE FROM beneficiaries;
DELETE FROM email_verification_tokens;
DELETE FROM webhook_events;

-- Ledger entries reference accounts, so they go before accounts.
DELETE FROM ledger_entries;

-- Audit rows reference users with ON DELETE SET NULL, but we are deleting the
-- users anyway, so remove the whole trail rather than leaving orphaned rows.
DELETE FROM audit_log;

-- Only accounts owned by users. The PLATFORM and EXTERNAL counterparty accounts
-- have user_id IS NULL and are deliberately preserved: they are system-level,
-- and the app recreates them lazily if needed.
DELETE FROM accounts WHERE user_id IS NOT NULL;

DELETE FROM users;

COMMIT;

-- Verify
SELECT
    (SELECT count(*) FROM users)      AS users,
    (SELECT count(*) FROM accounts)   AS accounts,
    (SELECT count(*) FROM ledger_entries) AS ledger_entries;
