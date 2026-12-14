# PaySplit

Automatic salary splitting: salary lands in a dedicated virtual account, the
user's rules run in priority order, and every movement is recorded in a
double-entry ledger.

Backend API only — the web and mobile apps are separate clients.

## Status

Early. Working: the split engine, the ledger core, the HePaid adapter, split
execution, and auth scaffolding. See `docs/DECISIONS.md` for what was chosen
and why.

## Requirements

- Python 3.13+
- A Postgres database — Supabase free tier (see below)
- [`uv`](https://docs.astral.sh/uv/)

## Setup

```bash
cp .env.example .env      # then fill it in
uv sync
```

`.env` holds real secrets and is gitignored. `.env.example` documents the
variable names.

### Database (Supabase)

Create a free project at supabase.com, then Project Settings → Database →
Connection string. Use two different URLs for two different jobs:

| Use | Which Supabase URL |
|---|---|
| The app | **Connection pooling**, port `6543` |
| The test suite | **Direct connection**, port `5432` |

`DATABASE_URL` goes in `.env`:

```
DATABASE_URL=postgresql+psycopg://postgres.PROJECT:PASSWORD@aws-0-REGION.pooler.supabase.com:6543/postgres?sslmode=require
```

For tests, create a second database in the same project (via the direct
connection, in the Supabase SQL editor or psql):

```sql
CREATE DATABASE paysplit_test;
```

then point `TEST_DATABASE_URL` at it over the **direct** connection:

```
TEST_DATABASE_URL=postgresql+psycopg://postgres:PASSWORD@db.PROJECT.supabase.co:5432/paysplit_test?sslmode=require
```

Those tests drop and recreate every table on every run, so they get their own
database, never the app's. `tests/conftest.py` checks the database name before
running and refuses anything that isn't clearly a test database or localhost.

Use the direct URL for tests rather than the pooler: Supabase's transaction-mode
pooler doesn't support prepared statements, and DDL across a pooled connection
is more trouble than it's worth for a suite that runs in seconds.

Create the app's tables once, against the app database:

```bash
uv run python -c "from paysplit.db.models import Base; from paysplit.db.session import get_engine; Base.metadata.create_all(get_engine())"
```

## Sandbox mode (driving the demo)

Third-party callbacks — email verified, KYC approved, salary received — normally
arrive from providers. Until those adapters are wired, `SANDBOX_MODE=true`
exposes endpoints that stand in for them. They act only on the caller's own
account; the ledger work they trigger is the real code path.

Set `SANDBOX_MODE=true` in `.env`, then, with `{{token}}` from login:

```
POST /sandbox/verify-email     # stand-in for the verification link
POST /sandbox/kyc/approve      # stand-in for the KYC webhook
POST /wallets                  # create a destination
POST /beneficiaries
POST /rules  {"activate": true}
POST /sandbox/pay-in  {"amount": 60000000}
```

`pay-in` is the whole loop: it records a confirmed salary, posts
`platform -> salary` to the ledger, and runs the split — so the response carries
the execution status, the amount allocated and the remainder.

Deposits are deduplicated per payment, not per month: sending `pay-in` again
records a second real deposit. Only the **first** gets an automatic split; a
later one in the same month is recorded and left unallocated, with
`unallocated_reason: "cycle_already_split"`, and can be split with
`POST /splits/run-now`.

With `SANDBOX_MODE` unset these routes return 404.

## Run

```bash
uv run uvicorn paysplit.api.main:app --reload
```

OpenAPI docs are served at `/docs` and the raw spec at `/openapi.json`.

## Test

```bash
uv run pytest -q
```

Engine tests are pure and always run. Ledger and split-service tests need a
real Postgres because they test row locks and unique constraints; set
`TEST_DATABASE_URL` to run them and they are skipped otherwise.

## Layout

```
src/paysplit/
  engine/      pure allocation logic, no I/O
  ledger/      double-entry postings; balances are derived, never stored
  services/    orchestration: turns engine output into ledger + provider calls
  providers/   PaymentProvider and VerificationProvider ports, HePaid adapter
  db/          SQLAlchemy models, pooled engine, transaction scope
  api/         FastAPI routes
  auth/        passwords, tokens, eligibility guards
```

The dependency direction only ever points inward: `api` → `services` →
`engine`/`ledger`. The engine imports no vendor SDK, which is what makes it
testable without a database or network.
