# PaySplit API

Automatic salary splitting. Salary lands in a dedicated collection account, the
user's rules run in priority order, and every movement is recorded in a
double-entry ledger.

Backend only — the web and mobile clients consume this API.

**Live:** https://paysplit-feq5.onrender.com/docs

---

## Contents

- [What it does](#what-it-does)
- [Approach](#approach)
- [Quick start](#quick-start)
- [Running it](#running-it)
- [Database migrations](#database-migrations)
- [API overview](#api-overview)
- [Testing](#testing)
- [Deployment](#deployment)
- [Security](#security)
- [What is deliberately not built](#what-is-deliberately-not-built)
- [Project layout](#project-layout)

---

## What it does

A user receives salary into a dedicated virtual account, then PaySplit distributes
it according to rules they configured in advance:

> ₦600,000 arrives. Rules: 10% tithe, ₦100,000 to mother, save ₦200,000.
> Each pay cycle the money moves automatically, and every kobo is accounted for.

The API covers the whole backend: registration and email verification, identity
verification, wallets and beneficiaries, split rules, execution, a double-entry
ledger, transaction history, receipts, statements, notifications, and an admin
surface.

---

## Approach

The graded difficulty in this product is not the API surface — it is doing money
correctly, once, under concurrency and retries. Four decisions carry that.

### 1. Money is integer kobo, and percentages are exact

No floats anywhere. Percentages are parsed as `Fraction` and **floored**, so the
sum of allocations can never exceed the salary. The remainder stays in the salary
account; it is never reallocated to make the numbers look tidy.

### 2. The allocation engine is pure

`engine/split.py` takes a salary and a list of rules, and returns what happened.
It touches no database, calls no provider, sends no email. That makes every edge
case — zero salary, over-allocation, percentages that don't divide evenly — a
millisecond-long test rather than a fixture-heavy one.

Rules run in ascending priority; ties break on creation order. Each rule is
checked against the funds left *after* earlier successes. A rule that cannot be
fully funded is **skipped**, not partially paid, with the reason recorded.

### 3. Balances are derived, never stored

There is no `balance` column. A balance is `SUM(amount)` over an account's ledger
entries, so it cannot drift from its history. Every movement posts balanced legs
in one transaction, and the ledger refuses to write a movement that doesn't sum to
zero.

### 4. Idempotency is per payment, not per period

- Deposits are deduplicated on the provider reference. Every real credit is stored.
- At most **one automatic split per user per pay cycle**, enforced by a partial
  unique index — while a second deposit in the same month is still recorded and
  can be split manually.
- A payment can never be split twice; `split_executions.salary_payment_id` is unique.
- Transfers carry a **derived** idempotency key (`salary_reference:rule_id`), so a
  retry after a crash computes the same key instead of paying twice.

Where a provider's answer is unknown — timeout, 5xx, unrecognised status — the
transfer stays **pending**, never failed. Retrying a payment that actually
succeeded is the one error you cannot apologise your way out of.

Full reasoning, including rejected alternatives, is in [`docs/DECISIONS.md`](docs/DECISIONS.md).

---

## Quick start

**Requirements:** Python 3.13+, [`uv`](https://docs.astral.sh/uv/), a PostgreSQL
database (Supabase free tier works).

```bash
git clone https://github.com/brownstyl/paysplit.git
cd paysplit
cp .env.example .env      # then fill it in
uv sync
```

### Minimum `.env`

```ini
SECRET_KEY=              # openssl rand -hex 32
DATABASE_URL=            # postgresql+psycopg://... (pooled, port 6543 on Supabase)
PUBLIC_BASE_URL=         # absolute URL used in emailed links
SANDBOX_MODE=true        # exposes /sandbox/* for demoing without providers
```

Optional but expected in a real deployment:

```ini
MAIL_TRANSPORT=api       # "api" or "smtp"; use api where SMTP egress is blocked
SMTP_PASSWORD=           # ZeptoMail send-mail token
MAIL_FROM=noreply@example.com
DOJAH_APP_ID=            # Nigeria KYC
DOJAH_SECRET_KEY=        # sent raw in Authorization - no Bearer prefix
DOJAH_WEBHOOK_SECRET=    # webhook signing secret (not the API key)
SENTRY_DSN=              # optional error tracking
```

`.env` is gitignored. `.env.example` documents every variable with blank values.

---

## Running it

```bash
uv run uvicorn paysplit.api.main:app --reload
```

- Swagger UI: <http://127.0.0.1:8000/docs>
- OpenAPI spec: <http://127.0.0.1:8000/openapi.json>
- Health: <http://127.0.0.1:8000/health>

### Making an administrator

```bash
uv run python scripts/make_admin.py you@example.com
```

A script, not an endpoint — a route that grants admin is one bug away from
privilege escalation.

### Driving the demo without providers

`SANDBOX_MODE=true` exposes three endpoints that stand in for provider callbacks:

| Endpoint | Stands in for |
|---|---|
| `POST /sandbox/verify-email` | the verification link |
| `POST /sandbox/kyc/approve` | the KYC provider's webhook |
| `POST /sandbox/pay-in` | a salary arriving at the collection account |

They act only on the caller's own account, and the ledger work they trigger is the
real code path. With the flag off, all three return 404.

---

## Database migrations

`create_all` creates missing **tables**; it never alters an existing one. Anything
that changes a column, constraint or index needs one of these, run by hand in the
Supabase SQL editor. All are idempotent.

| Script | Change |
|---|---|
| `2026-12-14_idempotency.sql` | drops `uq_salary_user_cycle`, adds `split_executions.pay_cycle`, creates `uq_auto_split_user_cycle` |
| `2026-12-14_email_tokens.sql` | creates `email_verification_tokens` |
| `2026-12-14_token_purpose.sql` | adds `purpose` (password reset shares the table) |
| `2026-12-14_notifications.sql` | creates `notifications` and `notification_preferences` |

---

## API overview

All routes are documented at `/docs`. Grouped by concern:

**Auth** — `register`, `login`, `refresh`, `me`, `me/profile`, `verify-email`
(GET renders a confirm page, POST consumes), `resend-verification`,
`forgot-password`, `reset-password`

**KYC** — `kyc/start` (BVN or NIN), `kyc/status`, `kyc/liveness`; results also
arrive at `POST /webhooks/dojah`

**Destinations** — wallets and beneficiaries: create, read, update, delete;
`wallets/{id}/move-to-salary` for internal transfers

**Rules** — create, list, edit, `rules/{id}/status` to pause/resume/activate

**Money** — `me/salary-account`, `splits/run-now`, `splits`, `splits/{id}`
(with per-rule breakdown), `transfers`, `dashboard`

**Records** — `transactions` (paginated, filterable), `transactions/{id}`,
`receipts/{id}`, `statements` (CSV)

**Notifications** — `notifications`, mark read, `me/notification-preferences`

**Admin** — `admin/stats`, `admin/users`, `admin/users/{id}`,
`admin/users/{id}/pay-in`, `admin/salary-transactions`,
`admin/reconciliation/stale-transfers`

**Privacy** — `me/export` returns everything held about the caller

**Webhooks** — `/webhooks/dojah`, `/webhooks/hepaid` (GET answers URL
verification, POST settles events)

A ready-to-import Postman collection is at
[`docs/paysplit.postman_collection.json`](docs/paysplit.postman_collection.json).

---

## Testing

```bash
uv run pytest -q
```

| Layer | Needs | What it proves |
|---|---|---|
| Engine | nothing | priority order, percentages off the original salary, skip-on-insufficient, rounding |
| Ledger | Postgres | balanced movements, derived balances, overdraw refusal |
| Split service | Postgres | one execution per payment, reversal on failure, clearing flow |
| Idempotency | Postgres | duplicate reference, one auto-split per cycle, manual retry refused |
| Admin auth | Postgres | non-admins get 404, every admin route declares the guard |
| Dojah adapter | nothing | unknown status never means approved; HMAC verification |

Database tests use a **separate database** (`TEST_DATABASE_URL`) and reset the
schema per test. `tests/conftest.py` refuses to run against anything whose name
doesn't look like a test database, because those tests drop tables.

---

## Deployment

Render, via [`render.yaml`](render.yaml). Build with `pip install .`, serve with
`uvicorn`, health check on `/health`. Secrets are set in the dashboard, never in
the repo.

```bash
uv run python scripts/check.py            # imports, settings, DB, schema, engine
uv run python scripts/check_email.py you@example.com
uv run python scripts/simulate_dojah_webhook.py <reference> Complete
uv run python scripts/simulate_hepaid_webhook.py <reference> successful
```

The simulation scripts sign with the local secret and post to `PUBLIC_BASE_URL`,
so a `200` proves signature verification and settlement without waiting on a
provider.

See [`docs/DEMO.md`](docs/DEMO.md) for the end-to-end walkthrough and
[`docs/HEPAID_WEBHOOK.md`](docs/HEPAID_WEBHOOK.md) for the webhook contract.

---

## Security

- Passwords hashed with bcrypt; JWT access and refresh tokens are **type-tagged**,
  so a refresh token cannot pose as an access token
- Verification and reset tokens stored as SHA-256 **hashes**, single-use, expiring;
  reset tokens live 30 minutes, verification tokens 24 hours
- Emailed links land on a page that does **not** consume the token — mail providers
  fetch links to scan them, and a GET that verified would spend the token before
  the user clicked
- Every financial read is scoped by `user_id`; another user's id returns 404, not 403
- Admin routes return 404 to non-admins, so the surface isn't discoverable
- Rate limiting on login, register, resend, password reset and sandbox pay-in
- Audit rows record who did what, including admin views of user data
- Identifiers (BVN/NIN, account numbers) are masked in responses and never written
  to logs or the audit trail
- Webhook payloads are never trusted for amounts — the stored amount settles

---

## What is deliberately not built

Stated rather than left to be discovered.

| Gap | Why |
|---|---|
| **Real beneficiary transfers** | HePaid's documentation URL in the brief was malformed and the host never resolved, so endpoint paths could not be confirmed. The adapter implements the port; the demo uses wallet destinations, which never call out. |
| **Provider-provisioned virtual account** | Depends on the payment provider. Provisioning is attempted and falls back to a local account. |
| **PDF statements** | CSV is implemented. A hand-rolled PDF generator could not be verified in the timebox, and a malformed statement is worse than none. |
| **Beneficiary account-name lookup** | Needs a provider endpoint that wasn't confirmable. |
| **Reconciliation auto-resolution** | Stale transfers are detected and surfaced. They are not resolved without asking the provider — guessing an outcome is how money is paid twice. |
| **In-app push/SMS** | Email and in-app feed only. |

Payment integration status is documented in
[`docs/TOOL_CHOICE.md`](docs/TOOL_CHOICE.md).

---

## Project layout

```
src/paysplit/
  api/         FastAPI routers - auth, kyc, destinations, splits, transactions,
               receipts, dashboard, notifications, admin, export, webhooks, sandbox
  engine/      pure allocation logic; imports nothing but the stdlib
  ledger/      double-entry postings; balances derived, never stored
  services/    orchestration: split execution, deposits, verification, email,
               notifications, audit, rate limiting, reconciliation, accounts
  providers/   PaymentProvider and VerificationProvider ports; HePaid and Dojah
               adapters; region router
  db/          SQLAlchemy models, pooled engine, transaction scope
  auth/        password hashing, JWT, eligibility guards

tests/         engine, ledger, split service, idempotency, admin auth, Dojah
docs/          DECISIONS.md, TOOL_CHOICE.md, DEMO.md, HEPAID_WEBHOOK.md, Postman
scripts/       migrations, admin creation, wiring and webhook checks
```

Dependency direction points inward: `api` → `services` → `engine`/`ledger`. The
engine and ledger import no vendor SDK, which is what makes them testable without
a network or a database.
