# Demo script

3–5 minutes, in the order that proves the most with the least talking.

Open `/docs` **two minutes early** — Render free instances sleep after ~15 idle
minutes and the first request takes 30–60s.

## 0. Warm-up (before recording)

```
GET /health
```

## 1. Register → real email (~40s)

`POST /auth/register`

Say: *"Registration writes the user, provisions the accounts it will need, and
emails a verification link. The token is stored hashed and single-use."*

Show the email arriving. Click the link.

**Expect a page with a "Verify my email" button, not a JSON response.**

Say: *"The GET doesn't consume the token — Gmail scans links in emails, and a
scanner would otherwise spend it before I clicked."*

Click the button → `{"status":"verified"}`.

## 2. KYC gate (~30s)

`POST /sandbox/verify-email` is not needed — already verified by email.

`POST /sandbox/kyc/approve`

Say: *"In production this is the provider's webhook. Disbursement is blocked
until KYC is approved, and that's enforced in a dependency, so a direct API call
can't skip it."*

## 3. Destinations (~50s)

`POST /wallets` → `{"name":"Savings","category":"savings","target_amount":50000000}`

`POST /rules` → `{"name":"Tithe","wallet_id":"…","method":"percent","value":"10","priority":1,"activate":true}`

`POST /rules` → `{"name":"Rent","wallet_id":"…","method":"fixed","value":"20000000","priority":2,"activate":true}`

Say: *"One rule per destination is a partial unique index, not an app check —
two concurrent requests both read 'no rule yet' and insert."*

Try a second rule on the same wallet → **409**. That's the index.

## 4. The split (~80s) — the core

`POST /sandbox/pay-in` → `{"amount": 60000000}`

Say: *"60,000 naira in kobo. This records a confirmed salary, posts
platform → salary in the ledger, then runs the split on the same code path a
real webhook uses."*

Read the response: `split_status`, `allocated_total`, `remaining`.

`GET /splits/{id}` → the per-rule breakdown: 10% = 6,000, 20,000 fixed, what
was skipped and why.

`GET /dashboard` → allocated vs remaining, wallet balances.

Say: *"Everything derives from the ledger. There's no balance column to drift."*

## 5. Prove it can't double-pay (~40s)

`POST /sandbox/pay-in` again → same amount.

Response: `unallocated_reason: "cycle_already_split"`.

Say: *"The deposit is recorded — it's real money — but only one automatic split
runs per cycle, enforced by a partial unique index on (user, cycle) where trigger
is automatic. A second deposit can be split manually with Run Now, and the same
payment can never be split twice."*

`POST /splits/run-now` → manual execution for the unallocated deposit.

`POST /splits/run-now` again → **409**. Already split.

## 6. Records (~30s)

`GET /transactions` → one row per movement, not per ledger entry.

`GET /receipts/{movement_id}` → receipt.

`GET /statements` → downloads CSV.

## 7. Admin (~40s)

`PATCH /admin/me` → change first name.

`GET /admin/stats` → users, verified, kyc, total salary.

`GET /admin/users` → eligibility flags per user.

`POST /admin/users/{id}/pay-in` → `{"amount": 5000000}`, same `record_deposit`
path, audited with the admin's id.

## 8. Close (~20s)

Say: *"Two things are deliberately not built, and I'd rather name them than have
you find them: real KYC, because I couldn't complete a Dojah sandbox signup, and
beneficiary transfers, because HePaid's docs URL in the brief was malformed and
never resolved. Both sit behind ports — the engine, ledger and scheduler never
import a provider SDK, so each is one adapter file."*

## Things that will bite on camera

- **Cold start.** Warm up first.
- **One salary per cycle.** Use a fresh email for a second full demo.
- **Don't demo a beneficiary rule.** It calls HePaid's transfer endpoint, whose
  contract was never confirmed. Wallet-only splits never call out.
- **`SANDBOX_MODE` must be true** or the `/sandbox/*` routes 404.
- **Token expiry** — access tokens last 60 minutes. Log in again if a call
  suddenly 401s.
