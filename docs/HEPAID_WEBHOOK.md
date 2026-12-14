# HePaid webhook contract

Everything HePaid's team needs to register and send events to this backend.

## Endpoint

```
POST https://paysplit-feq5.onrender.com/webhooks/hepaid
```

Register exactly that URL. There is **no `/api` prefix** — the router mounts at
`/webhooks`.

A `GET` on the same path returns `{"status":"ready","endpoint":"hepaid"}` with
`200`. Use it for URL verification; it has no side effects.

## Authentication

We verify a signature on every request and reject anything that fails.

| Item | Value |
|---|---|
| Header | `x-hepaid-signature` |
| Algorithm | HMAC-SHA256 over the **raw request body bytes** |
| Key | the shared webhook secret (not the API key) |
| Encoding | lowercase hex |

**This is our assumption.** HePaid's documentation URL in the project brief was
malformed and never resolved, so the header name and algorithm above are what we
implemented against, not what was confirmed. If HePaid uses a different header
or algorithm, send it and the adapter changes in one place:
`src/paysplit/providers/hepaid.py::verify_webhook`.

If `HEPAID_WEBHOOK_SECRET` is unset, **every** delivery is rejected with `401` by
design. Set the secret before registering.

## Payload we expect

```json
{
  "event_id": "evt_abc123",
  "event": "transfer.successful",
  "data": {
    "reference": "sal_ref:rule_id",
    "status": "successful",
    "failure_reason": null
  }
}
```

| Field | Required | Notes |
|---|---|---|
| `event_id` | yes | deduplication key; a repeat is a no-op |
| `event` | yes | recorded as `event_type`, not interpreted |
| `data.reference` | yes | matched to our transfer or salary payment |
| `data.status` | yes | mapped to our state, see below |
| `data.failure_reason` | no | stored when present |

## Status mapping

We map to four internal states. **Unrecognised values map to `pending`, never to
failed** — retrying a payment that actually succeeded is the failure we most want
to avoid.

| HePaid sends | We store |
|---|---|
| `pending`, `processing`, `queued` | pending |
| `successful`, `success`, `completed` | success |
| `failed`, `declined`, `reversed` | failed |
| anything else | pending (treated as uncertain) |

## Responses

| Code | Body | Meaning |
|---|---|---|
| `200` | `{"status":"processed"}` | settled a transfer or confirmed a salary |
| `200` | `{"status":"duplicate"}` | same `event_id` seen before; safe to stop retrying |
| `200` | `{"status":"unmatched"}` | signature valid, no record matches the reference |
| `401` | `{"detail":"Invalid signature"}` | wrong secret, or our secret is unset |
| `400` | `{"detail":"Malformed payload"}` | body is not the JSON shape above |

**Treat any `2xx` as done.** We return `200` for duplicates deliberately, so a
retry loop terminates.

## Retries

We are idempotent on `event_id`, so retries are safe and expected. Send the same
`event_id` for the same event.

Note: the API runs on Render's free tier and sleeps after ~15 minutes idle. The
first delivery after a quiet period can take 30–60 seconds and may time out on
your side. Retry rather than treating it as a failure.

## What we do with an event

1. Verify the signature against the raw body.
2. Insert the event with a unique `(provider, event_id)`. A repeat stops here and
   returns `duplicate`.
3. Look up our `Transfer` by `provider_reference`, then our `SalaryPayment`.
4. Settle it — transfer success moves money from clearing to external; transfer
   failure returns it to the salary account and emails the user.
5. Commit once. An event is never marked seen while the work it describes is
   unapplied.

We never trust amounts from the payload. The amount that settles is the amount we
recorded, so a malformed `amount` field cannot move money.

## Testing it without HePaid

```bash
uv run python scripts/simulate_hepaid_webhook.py <reference> successful
```

(If the script does not exist yet, the Dojah equivalent shows the pattern, or
use curl with a locally computed HMAC.)
