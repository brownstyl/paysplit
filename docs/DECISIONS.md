# Decisions
A running log of what I decided, why, and what I rejected. Written as I go so the
reasoning is on the record rather than reconstructed at the end.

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


