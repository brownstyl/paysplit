-- Idempotency is per salary payment, not per pay cycle.
--
-- Run this yourself in the Supabase SQL editor. Everything here is idempotent,
-- so a partial run can be re-run.
--
-- What changes:
--   1. salary_payments loses the (user_id, pay_cycle) unique constraint, so a
--      second real deposit in the same month is recorded instead of rejected.
--   2. split_executions gains a pay_cycle column, backfilled from its salary
--      payment.
--   3. A partial unique index allows at most one AUTOMATIC execution per user
--      per cycle, while leaving manual runs unconstrained.
--
-- Step 1: drop the constraint that would lose a second deposit.

ALTER TABLE salary_payments
    DROP CONSTRAINT IF EXISTS uq_salary_user_cycle;

-- Step 2: add pay_cycle to split_executions.
-- Nullable first, because existing rows don't have a value until backfilled.

ALTER TABLE split_executions
    ADD COLUMN IF NOT EXISTS pay_cycle VARCHAR(7);

UPDATE split_executions AS se
SET pay_cycle = sp.pay_cycle
FROM salary_payments AS sp
WHERE se.salary_payment_id = sp.id
  AND se.pay_cycle IS NULL;

-- Only enforce NOT NULL if every row was matched. If this raises, some
-- execution points at a missing salary payment - investigate before setting it.

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM split_executions WHERE pay_cycle IS NULL
    ) THEN
        RAISE EXCEPTION
            'split_executions.pay_cycle still NULL for some rows; fix the orphans before setting NOT NULL';
    END IF;
END
$$;

ALTER TABLE split_executions
    ALTER COLUMN pay_cycle SET NOT NULL;

-- Step 3: at most one automatic split per user per cycle.
-- Partial index, so manual executions are never blocked by it.

CREATE UNIQUE INDEX IF NOT EXISTS uq_auto_split_user_cycle
    ON split_executions (user_id, pay_cycle)
    WHERE trigger = 'automatic';
