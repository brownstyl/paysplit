# Tool choices

What I used, and why. Every third party is a free sandbox; nothing here needs a
paid plan.

## Language and framework

**Python 3.13 + FastAPI.** The interesting problem in this project is money
logic, not request plumbing, so I wanted a framework where the API layer is
thin and boring. FastAPI gives me request validation and an OpenAPI document
for free, which matters because a separate frontend team has to build against
this without talking to me. Pydantic models are also the validation layer, so
bad input is rejected before any of my code runs.

**Rejected: Django.** It brings an ORM, an admin and a lot of convention I'd
spend time disabling. **Rejected: Node/Express.** Equally capable, but Python's
`Fraction` and integer semantics make the money code simpler to get right and
easier to test.

## Database

**PostgreSQL on Supabase (free tier).** Two requirements drove this. First, the
ledger needs real row locks — `SELECT … FOR UPDATE` — because two webhooks
arriving together must not both see the same balance and both spend it. Second,
"one rule per destination" needs partial unique indexes, which are a Postgres
feature. Both are load-bearing, not conveniences.

Supabase because it is free, managed, and listed in the scope document as a
suggested option. The region is `eu-west-1`; the API is deployed in Frankfurt to
keep the hop short.

**Rejected: SQLite.** No row-level locking. Every concurrency test would pass
and production would still double-spend. A test suite that can't fail the way
production fails is worse than no test.

**Rejected: a local Postgres in Docker.** I scaffolded one early and removed it.
It isn't in the brief, it only works on my machine, and the app needs a hosted
database for the deployment anyway. One database, same shape in dev and prod.

## Money representation

Integer kobo throughout. No float anywhere, and percentages parsed as exact
`Fraction` values then floored. The floor is what guarantees total allocations
can never exceed the salary — the one invariant that must not break. See
`docs/DECISIONS.md` for why rounding-to-nearest was rejected.

## Payments

**HePaid sandbox.** Provided by the assessment. It sits behind a
`PaymentProvider` port with `create_virtual_account`, `pay_in`, `transfer`,
`verify_webhook` and `parse_webhook`, so the engine, ledger and scheduler never
import a vendor SDK. Swapping to Paystack or Flutterwave means writing one
adapter file, not touching the split logic.

Transfer idempotency keys are derived, not random: `f"{salary_reference}:{rule_id}"`.
A retry after a crash recomputes the same key and the provider collapses it. A
random key stored elsewhere protects only the retries that remember to look it
up.

## Identity verification

Nigerian path (NIN/BVN + liveness), behind a `VerificationProvider` port with a
region router, so an international adapter can be added without changing the
rest of the system. Disbursement is gated on `kyc_status = approved` as a
dependency, not a UI condition — a direct API call cannot bypass it.

## Scheduling

A small polling worker rather than a cron tied to the salary date. The PRD is
explicit that the expected date must not trigger a split; the only trigger is a
confirmed payment with funds available. So the worker's query is "confirmed
salaries with no execution", and a date never appears in it. Uniqueness is
enforced by a database constraint on the salary payment, not by a flag, because
two workers can both read a flag as false.

## Auth

JWT access + refresh tokens, bcrypt password hashing. The refresh token is
type-tagged so it can't be used as an access token. Login compares against a
dummy hash when the email doesn't exist, so response time doesn't reveal which
accounts are real. Password reset and email verification share one token table,
discriminated by purpose, storing only hashes.

## Identity verification

**Dojah sandbox** — Nigerian BVN/NIN lookup plus a liveness check, behind a
`VerificationProvider` port with a region router. The split engine, ledger and
scheduler never import it.

Three choices worth naming:

- **The secret key is sent raw, with no `Bearer` prefix.** Dojah returns 401
  otherwise, and that 401 looks like a credentials problem rather than a
  formatting one — worth a comment in the code.
- **An unrecognised `verification_status` maps to pending review, never to
  approved.** Provider vocabularies grow; a new status arriving tomorrow must not
  be able to open the money gate by being unhandled.
- **The region router raises on an unsupported country instead of defaulting to
  Nigeria.** Defaulting would run BVN checks against a Kenyan identity and
  produce a confident, wrong rejection.

Identifiers are never logged, never echoed in a response, and never written to
the audit trail — audit rows record *that* a BVN check ran and its outcome, not
the number.

## Email

**ZeptoMail, over SMTP or HTTPS.** The credentials came with the brief, so this
is a real integration rather than a stub. Two transports exist because many PaaS
hosts block outbound 587/465; the HTTPS API goes out on 443, which is always
open. `MAIL_TRANSPORT=api` switches, with no code change.

Emailed links land on a page that does **not** consume the token — Gmail fetches
links to scan them, and the first version had its token spent by the scanner
before the user clicked.

## Hosting

Render free tier for the API, configured in `render.yaml`. Secrets are set in
the dashboard and never committed; `.env` is gitignored and `.env.example` ships
with blanks. Database is Supabase free tier in `eu-west-1`; the API runs in
Frankfurt so queries stay inside Europe.

## What is deliberately missing, and why

Judgement is graded, so the gaps are stated rather than hidden:

- **Real beneficiary transfers.** HePaid's documentation URL in the brief was
  malformed and the host would not resolve, so endpoint paths could not be
  confirmed. The adapter implements the port; the demo uses wallet destinations,
  which never call out.
- **Provider-provisioned virtual accounts.** Depends on the payment provider.
- **Reconciliation is detection, not correction.** It finds transfers pending
  longer than any provider should take and surfaces them, but refuses to mark
  them resolved without asking the provider — guessing an outcome is how money
  is paid twice.
- **PDF statements and in-app notifications.** CSV and email only.

## What I'd change with more time

- Real database migrations (Alembic) instead of `create_all` plus hand-written
  scripts, so schema changes are reviewable and reversible.
- A proper queue (Celery or a Postgres-backed one) for transfers, instead of a
  polling worker, so retries have backoff and visibility.
- A scheduled reconciliation worker with provider lookup, not just detection.
- Statement PDFs as well as CSV.
