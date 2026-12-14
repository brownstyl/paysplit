# Decisions

A running log of what I decided, why, and what I rejected. Written as I go so the
reasoning is on the record rather than reconstructed at the end.

Three parts: the running log (dated, in the order things came up), then **tooling and
structure**, then the **decisions that carry correctness** — money handling, idempotency,
and the data model.

Every decision below names what it rejected and why. Where something is unverified it says
so, because a claim a reviewer can check and find false costs more than the gap it was
hiding.

---

## 2026-12-13 — Secrets never enter the repo

The brief hands out a HePaid sandbox key and SMTP credentials. That's convenient but
it's exactly the pattern that leaks: a key in `.env`, a repo with a GitHub remote, one
`git add -A` and the key is public forever.

So: `.env` is gitignored, along with `.env.*`, `*.pem`, `*.key`. Only `.env.example`
gets committed, and it holds variable *names* with empty values, no real secrets.

I also noticed `.venv/` wasn't ignored (the file had `./venv` and `*venv`, neither of
which matches `.venv/`), so the whole virtualenv could have been committed — thousands
of files and a Python binary in the history. Fixed that too.

**Rejected:** committing `.env` and relying on the repo being private. Private repos get
made public, get cloned to laptops, get shared with reviewers. Not worth it.

---

## 2026-12-13 — Money is integers, always

All amounts are integer minor units (kobo). No floats, not even briefly. `0.1 + 0.2`
is the classic reason: kobo math must be exact, and any float in the path gives you a
number that reconciles until it doesn't.

Currency is stored explicitly on each amount rather than assumed from context, so a
wallet or transfer can't silently change currency mid-flight.

**Rejected:** `Decimal` for money. It's correct, but slower and more ceremony than this
needs — the product only deals in whole kobo, so an integer makes the "allocations can
never exceed available funds" guarantee trivially checkable.

---

## 2026-12-13 — The split engine stays pure

`run_split()` takes a salary amount and a list of rules, and returns what happened. It
doesn't touch the database, doesn't call a payment provider, doesn't send email. Every
side effect lives above it.

Why: allocation is the hardest, most-graded part of this project, and purity means I can
test every edge case — zero salary, one rule bigger than the salary, percentages that
don't divide evenly, ten rules fighting over too little money — in milliseconds, with no
database and no network. It also keeps the brief's Appendix B promise that the core
engine never imports a vendor SDK.

**Rejected:** letting the engine write to the ledger directly. Tempting because it's one
fewer layer, but then the engine needs a DB session, tests need fixtures, and the pure
logic disappears under setup code. Better to have the engine return a plain result and a
service layer decide what to persist.

---

## 2026-12-13 — Over-allocation is skipped, not rejected

The PRD settles something I would have guessed wrong. My instinct was to reject a split
whose rules add up to more than the salary, so the user has to fix their rules. FR-19
says otherwise, and it's the better call:

- Rules run in ascending priority, priority 1 first.
- Each rule is tested against what's *left* after the rules before it succeeded.
- If the full amount isn't available, the rule is **skipped** — not partially paid —
  recorded as `Skipped — Insufficient Funds` with both the requested and available
  amounts, and the engine carries on to the next rule.
- Percentages are calculated off the **original** confirmed salary, not the shrinking
  balance, but still have to pass the funds check on their turn.
- Whatever's left stays in the salary account. It is never auto-swept anywhere.

So a user with 600,000 and rules for 400,000 + 300,000 gets the first paid, the second
skipped, status `Partially Completed`, and 200,000 left sitting in the account —
with a reason attached, not a stack trace and not a silent partial payment.

**Rejected:** raising an error and allocating nothing. Simpler to implement, but it puts
the burden on the user to reconstruct what went wrong, and one bad rule blocks the nine
good ones. Skipping degrades gracefully, which is what a money product should do.

---

## 2026-12-13 — Rounding floors, and the residual is never allocated

Percentage rules produce fractional kobo. `33%` of 30,000,001 kobo is
9,900,000.33 kobo, which is not a real amount of money.

Decision: every percentage allocation rounds **down** (floor). The fractions are simply
not paid. This guarantees the sum of all allocations is always ≤ the salary, which is the
one invariant that must never break. The leftover kobo stay in the salary account, so
nothing is created and nothing is lost — it just isn't allocated.

**Rejected:** rounding to nearest. It's more "accurate" per rule but can round a set of
rules *up* past the available funds, which forces me to then claw back from some rule —
and now I'm inventing a tie-break the PRD never asked for. Flooring has no such case.

---

## 2026-12-13 — The salary date never triggers a split

The expected-salary-date field is the most likely place for a subtle money bug, because it
*looks* like a trigger. It isn't. FR-08 is explicit: reaching the date must not cause a
split, and the UI must say "salary still awaited" rather than showing a completed run.

The only thing that starts a split is a **confirmed salary payment with funds available**,
coming from a provider webhook. The date is purely cosmetic — it drives a countdown label
and nothing else.

Consequence I have to handle: if the 28th comes and no salary lands, nothing runs and
nothing is marked done. That's correct behaviour, not a missed job.

**Rejected:** a cron that "runs the split on payday". It's the obvious design and it's
wrong — it would allocate from an empty or partially-funded account whenever a salary is
late, and it contradicts the PRD's definition of when a split may begin.

---

## 2026-12-13 — Idempotency keys are derived, not random

Every outgoing transfer carries an idempotency key, and the key is a deterministic hash of
(salary payment reference, rule ID). Not a random UUID stored peripherally.

Why: random keys only protect against a retry that remembers its key. If the process dies
after sending a transfer but before saving the key, the retry generates a fresh UUID and
pays the beneficiary twice. Deriving the key from the instruction means the second attempt
computes the same key no matter what state was lost, and the provider collapses it.

Same logic at the layer above: a unique constraint on (user, pay cycle) means a duplicate
webhook can't start a second execution even if it arrives twice concurrently.

**Rejected:** an `is_processed` boolean on the salary record. Two workers can both read
`false` before either writes `true`; only a database uniqueness constraint actually stops
the double run.

---

## 2026-12-13 — Balances are summed from the ledger, never stored

There is no `balance` column that gets `UPDATE`d. A balance is `SUM(amount)` over the
ledger entries for that account.

It costs a query, and I'll cache it later if it matters. What it buys is that the balance
cannot drift from the history — if the sum is wrong, the entries are wrong, and there is
no third place for the two to disagree.

Every movement is written as balanced debits and credits in one transaction, so a
half-written movement is impossible.

**Rejected:** a materialised balance column kept in sync by triggers. Faster to read, but
now correctness depends on every write path remembering to update it, and debugging a
mismatch means reconstructing which path forgot.

---

## 2026-12-13 — Postgres, with a pooled connection and one transaction per unit of work

Postgres for three reasons that actually matter here rather than because it's the
fashionable default: real row locks (`SELECT ... FOR UPDATE`), real partial unique
indexes, and real transactional DDL. All three are load-bearing in this design.

The pool is deliberately small (10 + 5 overflow). The app spends most of its time
waiting on provider HTTP calls, not the database, so a wide pool just means more
connections contending for the same rows. Bigger isn't safer here.

Every unit of work is one transaction: commit on success, roll back on any exception.
That is what makes "a split either fully happened or didn't happen at all" true rather
than aspirational.

I also set `lock_timeout`, `statement_timeout` and `idle_in_transaction_session_timeout`
on every connection. Without them, one stuck transaction holds a lock forever and the
whole app quietly wedges. Failing in five seconds is better than hanging.

**Rejected:** SQLite for development convenience. It has no row-level locking, so every
concurrency guarantee I'm building would pass its tests and then fail in production —
the worst possible outcome for a test suite.

**Rejected:** autocommit plus manual `BEGIN` calls scattered around. That is how
double-spends happen; whichever code path forgets a `BEGIN` still works in the happy
case and corrupts money under load.

---

## 2026-12-13 — Money leaves in two steps, through a clearing account

A beneficiary transfer is booked as **two** movements:

1. Salary account -> clearing account (when the transfer is sent)
2. Clearing account -> external account (when the provider confirms success)

The obvious design is one movement straight out, and it is wrong. The provider can
answer "pending", or not answer at all. If the money already left the ledger and the
transfer then fails, I have to invent a compensating entry, and while that's in flight
the user's balance is wrong. With a clearing account, an uncertain transfer is simply
money sitting in clearing — visible, honest, and reversible by one opposing entry.

It also means exactly one place holds "money we have sent but not yet confirmed", which
makes reconciliation against the provider a query rather than an archaeology exercise.

**Rejected:** one-shot debit of the salary account. Simpler to write, but every retry
path then has to reason about whether the debit already happened.

---

## 2026-12-13 — An unknown provider state is pending, never failed

The provider state map has a specific asymmetry: states I recognise map to their
meaning, and states I don't recognise map to `UNCERTAIN`, which is stored and treated as
`pending`.

Why it's not symmetric: marking an unknown state as failed triggers a retry. Retrying a
transfer that actually succeeded pays the beneficiary twice, and that is the one bug in
this whole system you cannot apologise your way out of. Treating it as still pending
costs a delay and a reconciliation run. The error is not symmetrical, so the handling
isn't either.

**Rejected:** defaulting unknown states to failed. It "makes progress" in the happy path
and is indefensible when the provider was just slow to say the word "successful".

---

## 2026-12-13 — One rule per destination is a database constraint, not a check

The PRD says a wallet or beneficiary can have at most one split rule. That is enforced
with partial unique indexes (`WHERE wallet_id IS NOT NULL`), not an application-level
"does a rule exist?" query before insert.

The application check is still there for a clean error message, but it is not the
guarantee. Two requests arriving together both read "no rule exists" and both insert;
only the index stops them. The check is UX, the index is correctness.

**Rejected:** relying on the service layer alone. It works flawlessly right up until the
one concurrent request it was never tested against.

---

## 2026-12-13 — Webhooks record first, then act, in one transaction

A webhook handler has to answer two questions: "have I seen this before?" and "what should
I do?". Getting the order wrong is how duplicate events become double payments.

So the handler inserts the event with its provider id, and a unique constraint on
(provider, provider_event_id) rejects the replay. Only then does it look up the transfer
and settle it. The insert and the settlement share **one** commit.

I wrote it with two commits first and it was wrong: if the process died between
"mark processed" and "actually do the work", the event would look handled forever and the
money would sit in clearing with nobody to notice. One commit means the event is either
fully handled or fully unhandled, and a retry finds it unhandled.

The response is 200 for a duplicate, not 409. The provider did nothing wrong and should
stop retrying; telling it "conflict" invites more retries of an event we already handled.

**Rejected:** processing the split inline in the webhook. Provider webhooks have short
retry windows, and a split involves several outgoing provider calls. Doing that work
inside the handler means the provider times out and retries while we are mid-split, which
is the exact scenario idempotency is supposed to protect against but shouldn't be asked
to carry alone. The webhook marks the salary confirmed; the worker splits.

---

## 2026-12-13 — Webhook payloads are not trusted for amounts

A valid signature proves the message came from the provider. It does not prove the
numbers in it are the ones we recorded. The handler looks up our own transfer or salary
by reference and uses the amount we stored.

Otherwise a single mishandled payload field — a naira amount where kobo was expected, an
"amount" that is actually a cumulative total — could settle a 5,000 kobo transfer as
5,000,000. Signature verification and amount validation are different jobs.

**Rejected:** accepting `data.amount` from the webhook and comparing it to ours. Comparing
is better than trusting, but the only safe source for "how much did we send" is our own
row, so that is what settles it.

---

## 2026-12-13 — Test fixtures refuse to run against anything but a test database

The ledger and split tests do `drop_all` then `create_all` so each case starts clean. That
is right for a scratch database and it is a loaded gun aimed at a real one, because the
obvious way to make the tests run is to point them at whatever `DATABASE_URL` happens to
hold — and at 2am that is the deployment database.

So `conftest.py` refuses to start if `TEST_DATABASE_URL` doesn't look like a throwaway
(database name containing "test", or a localhost host), and it deliberately does *not*
fall back to `DATABASE_URL`. A test run that errors out is annoying; a test run that
drops production is a different category of problem.

**Rejected:** falling back to `DATABASE_URL` when `TEST_DATABASE_URL` is unset. It makes
`pytest` work out of the box, which is exactly the property that makes the mistake easy.

---

## 2026-12-13 — Supabase for Postgres, not a local server

The scope document lists Supabase among the free hosting/database options, and the whole
project has to run on free tools. So the database is a Supabase project: a real hosted
Postgres, reachable from the deployment, with no local server to install or keep alive.

Two URLs, because they do different jobs. The app uses Supabase's connection pooler
(port 6543) — that is what the pooler is for, and it keeps the app inside Supabase's
connection limits. The test suite uses a **direct** connection (port 5432) to a separate
`paysplit_test` database, because the suite drops and recreates every table and because
the transaction-mode pooler doesn't do prepared statements well.

I had briefly added a `docker-compose.yml` to run Postgres locally. I removed it: nobody
asked for a local database, the brief doesn't mention Docker, and a container that only
works on the machine it was written on isn't part of the deliverable.

**Rejected:** SQLite for tests. No row locks, so the locking tests would pass and prove
nothing.

**Rejected:** one shared database for app and tests. The suite's `drop_all` would erase
whatever was there. Separate database, separate URL, and `conftest.py` checks the name
before it runs.

---

## 2026-12-14 — Idempotency is per salary payment, not per pay cycle

The original schema had a unique constraint on `salary_payments (user_id, pay_cycle)`.
That was wrong in a way that loses real money: if an employer pays twice in a month — a
bonus, a correction, a split payroll run — the second deposit is a genuine credit, and
rejecting it because the month is "taken" means the user's money never arrives.

So the rule is now:

- **Deposits are deduplicated per payment**, on `provider_reference` alone. Every real
  credit is recorded.
- **Automatic splits are limited to one per user per pay cycle**, enforced by a partial
  unique index on `split_executions (user_id, pay_cycle) WHERE trigger = 'automatic'`.
- A second deposit in the same cycle is recorded, marked confirmed, and left
  **unallocated**. It can be split by manual Run Now, and never automatically.
- **A given payment can never be split twice** — `split_executions.salary_payment_id` is
  unique, which covers manual runs too.

Why a partial index rather than a "has this cycle run?" check in the service: two workers
processing two deposits at the same moment both read "no automatic split yet" and both
proceed. Only the database can settle that race. The service check still exists — it gives
a clean `cycle_already_split` answer instead of an exception — but it is not the guarantee.

`pay_cycle` on a salary payment is now a label, not a lock. Copying it onto the execution
is what lets the index work without a join.

**Rejected:** keeping the per-cycle constraint and silently dropping the second deposit.
Losing a confirmed credit is worse than an unallocated balance, and it's the kind of bug
that surfaces as a support ticket months later.

**Rejected:** allowing unlimited automatic splits per cycle. Two deposits would each run
the full rule set, which pays every beneficiary twice in the same month — the exact
double-disbursement the brief calls out.

---

## 2026-12-14 — Email verification and password reset share one table

Both are "a short-lived, single-use credential delivered by email". Same lifecycle, same
threat model, same hashing. Two tables would mean two places to get expiry wrong and two
migration scripts to keep in step.

So one table with a `purpose` column, and **every lookup filters on it**. A reset token
must not be able to verify an email address, and a verification token must not be able to
change a password. That column is the whole safety of sharing.

Reset tokens live 30 minutes, verification tokens 24 hours. The asymmetry is deliberate: a
reset link is a credential to the entire account, so its window should be the shortest one
that's still usable.

**Rejected:** stateless signed tokens with no storage. They can't be revoked, and "resend"
would leave the previous link alive — which for a password reset means an old email in an
inbox stays a working key.

---

## 2026-12-14 — The verify link's GET does not consume the token

The first version verified on the GET, which is what a user clicking a link wants. It broke
in the most ordinary way possible: **Gmail fetches links in a message to scan them.** The
scanner hit the endpoint, spent the single-use token, and the human's click then got
"invalid or already used".

Now the GET checks the token is still usable and renders a button; the button POSTs. Link
scanners fetch, they don't submit forms. The cost is one extra click; the alternative is a
verification flow that fails for exactly the users who use a real mail provider.

**Rejected:** accepting the breakage as "fine for a demo". It would have failed during the
demo, on the only flow the reviewer tries first.

---

## 2026-12-14 — Startup fails loudly on misconfigured mail, not silently

A deployment with no `SMTP_PASSWORD` behaves identically to one with a wrong password:
registration succeeds, no email arrives, and the user is stuck with no explanation. The
only place the difference is visible is the server log.

So the app logs an error at boot if `SMTP_PASSWORD` is empty, if `PUBLIC_BASE_URL` still
points at localhost, or if token exposure is enabled. Configuration that fails silently is
worth shouting about once, where someone is actually looking.

**Rejected:** deriving the email base URL from `request.base_url`. Behind a proxy it
reports `http://` on an internal hostname, producing links that look correct and are dead.
An explicit `PUBLIC_BASE_URL` is the only reliable source.

---

## 2026-12-14 — Reconciliation detects, and refuses to guess

A transfer with a timeout or 5xx response is stored as PENDING because we genuinely don't
know whether it landed. Without provider API access, nothing resolves that state, so the
money sits in clearing and the transaction says "pending" forever.

`services/reconciliation.py` finds transfers pending longer than any provider should take
and surfaces them. It **does not** mark them success or failed. Inventing an outcome is
how a payment is paid twice or lost; a flagged transfer waiting for a human is slow and
correct.

`resolve_from_provider` is the seam: once the provider is reachable, a worker passes the
real state and the transfer settles through the same `settle_transfer` used by webhooks.

**Rejected:** auto-failing stale transfers after a timeout. It would clear the queue and
lose every payment that actually succeeded.

---

## 2026-12-14 — Admin is a role, and admin routes answer 404 to non-admins

Admin is `users.is_admin`, not a separate table: one identity system, one password policy,
one audit trail. A parallel admins table doubles the places a session bug can hide.

`require_admin` returns **404**, not 403. A normal user should not learn that `/admin/*`
exists at all — a 403 confirms the surface and invites probing.

Every admin action writes an audit row **with the admin's id**, so "who viewed this user's
ledger" is answerable. Admin pay-in goes through `record_deposit`, the same function a real
salary arrival uses, so an admin cannot create money the ledger can't balance.

Admins are created by `scripts/make_admin.py`, never by an HTTP endpoint. A route that
grants admin is one bug away from privilege escalation; a command requiring shell access is
not reachable from the internet.

---

## 2026-12-14 — Dojah: unknown status never means approved

The adapter maps Dojah's `verification_status` onto our own verification states. The
important line is the default: **anything not in the map becomes `PENDING_REVIEW`**, not
`APPROVED`.

A provider's status vocabulary is not a closed set. If Dojah adds `verified_manually` next
quarter, code that defaults to "unrecognised means fine" would approve identities it has
never actually checked — silently, and only for the new status. Defaulting to review means
a new status costs a support ticket instead of a fraudulent user.

The mapping table is tested with deliberately junk inputs (`"something_new"`, `""`,
`"0"`) asserting none of them ever produces APPROVED.

**Rejected:** a `else: return APPROVED` fallback for "looks positive" strings. It reads
fine and is exactly the bug.

## 2026-12-14 — The region router raises instead of defaulting

`for_country("KE")` raises `UnsupportedRegion` rather than falling back to the Nigerian
adapter. A default would run a BVN lookup against a Kenyan identity and return a confident
rejection, which is worse than an honest "we don't support that market yet".

This is also the seam the scope document asks for: adding a market is one entry in
`_ADAPTERS`, and nothing in the engine, ledger or scheduler changes.

## 2026-12-14 — Liveness cannot approve an identity by itself

The liveness endpoint requires KYC to be **already approved** before it will run, and a
pass does not change that status.

The reasoning is that liveness answers "is there a live face in this photo", not "does this
face belong to the person whose BVN we checked". Letting liveness approve identity would
mean a photograph of any living person satisfies KYC. The two checks are separate and the
order is enforced in code, not documented and hoped for.

---

# Part 1 — Tooling and structure

## Python + FastAPI

FastAPI generates the OpenAPI spec from the code itself, and the spec is a required
deliverable. That matters more than it sounds: a hand-written spec drifts from the
implementation within a day, and a spec generated from the route definitions cannot lie
about what exists.

It also gives an interactive `/docs` page, so a frontend developer can try a request
without me writing a client, and Pydantic validates input at the boundary — most of the
"validated inputs" requirement is a type annotation rather than a code branch.

**Rejected: Go.** Better runtime characteristics, but the same API surface means far more
boilerplate in three days, and I would have spent my time on serialisation instead of the
allocation engine, which is what is actually being graded.

## `uv` for everything

One tool for the Python version, the environment, and dependencies, with a lockfile. A
reviewer who runs `uv sync` gets the exact versions I tested against — no "works on my
machine" from a partially-pinned requirements file.

## `src/` layout

`src/paysplit/` rather than a top-level `paysplit/`. This forces the package to be imported
as an installed package rather than by accident from the working directory, which catches
path mistakes locally instead of on deploy. It also draws a clean line between application
code, tests, and configuration.

## Python version

`requires-python = ">=3.13"` and `PYTHON_VERSION=3.13` on Render.

My local environment runs a newer interpreter, and I checked whether that mattered before
narrowing the pin. It doesn't: nothing in the codebase needs anything past 3.13, and a
free host is far more likely to offer a stable 3.13 than a brand-new release. Pinning the
requirement to what the deployment provides is the safer direction.

---

# Part 2 — The decisions that carry correctness

## Salary is detected per deposit, never from a balance

The obvious design is "when the account balance goes up, split the difference". It is
wrong, because a balance changes for reasons that have nothing to do with new salary — a
wallet move back to the salary account, a refund, a correction. Diffing a balance cannot
tell new money from rearranged money.

Each deposit carries its own provider reference instead, and that reference is what
remembers "already handled". It is the reason the same salary can never be split twice,
and it is why the constraint that matters is unique on `provider_reference`, not on a date.

## The engine does no I/O — because a timeout is a duplicate

The engine calculates; it never sends money. Suppose it did both. The calculation runs,
the transfer call to the bank is slow, the request times out, and something retries by
calling the function again. The maths runs again — and mother is paid ₽100,000 twice.

Run a pure calculation twice and you get the same answer, and nobody is harmed. Separating
the arithmetic from the transfer is what lets me protect only the dangerous step with
idempotency, instead of trying to make the whole thing idempotent.

Concretely: transfers carry a derived key of `salary_reference:rule_id`. A retry after a
crash recomputes the same key and the provider collapses it. A random UUID stored
elsewhere only protects retries that remember to look it up.

## Skip, never part-pay

If the funds remaining cannot cover a rule's full request, that rule is **skipped** and
recorded with its requested and available amounts, and evaluation continues to the next
rule.

**Rejected: partially paying.** It produces a state the user never asked for — half a
rent payment — and every downstream reconciliation now has to reason about partial
obligations. Skipping is a clean "this did not happen, here is why".

**Rejected: rejecting the whole split.** One over-sized rule would block every other rule
from running, so a single mistake freezes the entire pay cycle.

## Rounding floors, and the residual stays put

Percentages are parsed exactly and floored. The sum of allocations can therefore never
exceed the salary, which is the one invariant that must hold no matter what.

The fractions are not redistributed. A percentage rule that silently pays slightly more
than its stated percentage is impossible to explain on a receipt.

---

# Part 3 — Payments, data and infrastructure

## Payments: HePaid was unreachable, Monnify and Paystack did not happen either

This is the honest version of the biggest gap in the submission.

The brief supplied a HePaid sandbox key and a documentation link. The link as received had
a space inside the hostname (`https://hepa id-docs.tobee.dev/`), and removing it did not
give me a host that resolved. I could not create a HePaid account, so I could never
confirm their endpoint paths, payload shapes, or signature scheme.

I then tried to route around it with two other Nigerian sandboxes — **Monnify**, then
**Paystack**. Neither came together inside the timebox: both need merchant/business
onboarding before a sandbox key is useful, and that step was not something I could
complete in the window I had. So the "just use another provider" fallback was not available
either.

What I did instead of faking it:

- Kept the `PaymentProvider` port (`create_virtual_account`, `pay_in`, `transfer`,
  `verify_webhook`, `parse_webhook`) and wrote the HePaid adapter against the documented
  shape, with endpoint paths clearly marked as unconfirmed.
- Built `/sandbox/*` endpoints that exercise the **real ledger**, not a mock: a pay-in
  posts `platform → salary` exactly as a real deposit would, and the split that follows is
  the same code path a webhook triggers.
- Documented the webhook contract HePaid would need to implement
  (`docs/HEPAID_WEBHOOK.md`), and marked `HEPAID_WEBHOOK_SECRET` empty so the endpoint
  fails closed with 401 rather than accepting anything.

**Rejected: a fake provider that always returns success.** It would have made the demo look
complete and proved nothing — the transfer path would "pass" while never touching a real
API, and a reviewer would reasonably assume it had been tested. A visibly unintegrated
provider with a working port is a smaller lie than a convincing mock.

**Rejected: silently switching to another provider's API shape.** Without a key I could not
test it either, so it would have replaced one set of unverified endpoints with another,
while making the writeup name a provider I had never reached.

The consequence is stated plainly in the verification section: beneficiary transfers are
unproven, and the demo uses wallet destinations, which never leave the platform.

## Supabase Postgres, reached only through the backend

The API is the only thing that talks to the database. Clients never hold a database
credential: everything goes through an authenticated HTTP request, where ownership is
checked by `user_id` on every query.

**Known gap, and I would fix this first with more time:** tables created by `create_all` and
by the migration scripts do not have row-level security enabled. Supabase's Data API is a
separate surface, and if the `public` schema is exposed there, RLS is the setting that stops
it serving rows directly. That should be enabled on every table and the Data API disabled
explicitly, rather than relying on no one calling it. It is a configuration change, not a
code change — but it is the kind of default worth stating rather than assuming.

## A webhook with no secret fails closed

`verify_webhook` returns `False` when no secret is configured, so every delivery gets 401.

That is deliberate. A webhook that can move money must never accept an unauthenticated
call, and "the secret isn't set yet" is not a reason to accept one — it is a reason to
reject everything until it is. The log says so explicitly at startup and at rejection time.

## A per-cycle split limit lives in the database, not in code

"At most one automatic split per user per pay cycle" is a partial unique index:
`(user_id, pay_cycle) WHERE trigger = 'automatic'`.

Two workers processing two deposits at the same moment both read "no split yet" and both
proceed. A service-level check cannot settle that race; the index can. The code keeps the
check as well, purely so the caller gets a clean `cycle_already_split` answer rather than
a constraint violation.

---

# Verification status

**70 tests pass with zero skips**, against a dedicated Postgres database. That includes the
engine's branches, ledger balance constraints, transfer idempotency, the once-per-cycle
rule, admin authorisation, and Dojah status mapping and signature verification.

Database-backed tests run against a separate `TEST_DATABASE_URL` and reset the schema per
test; `tests/conftest.py` refuses to run them against anything whose name doesn't look like
a test database, because they drop tables.

Beyond the suite, the live deployment was exercised end to end through the sandbox
endpoints: registration and email verification, KYC submission, salary pay-in, ledger
balances, transaction history, CSV statement download, notifications, and the data export.

**Not verified against a live provider:** beneficiary transfers. HePaid's documentation
URL in the brief was malformed and its host never resolved, so the adapter implements the
port but its endpoint contract is unconfirmed. See `docs/TOOL_CHOICE.md`.

