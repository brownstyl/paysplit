"""Send a correctly-signed HePaid webhook to your own API.

    uv run python scripts/simulate_hepaid_webhook.py <reference> successful

Mirrors scripts/simulate_dojah_webhook.py. Signs with HEPAID_WEBHOOK_SECRET so a
200 proves signature verification, event recording and settlement without
waiting for HePaid to exist.

Targets PUBLIC_BASE_URL, so set it to the deployed URL to test Render.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys

import httpx

from paysplit.config import get_settings

STATES = {"successful", "failed", "pending"}


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: uv run python scripts/simulate_hepaid_webhook.py <reference> [successful|failed|pending]")
        return 2

    reference = sys.argv[1]
    state = sys.argv[2] if len(sys.argv) > 2 else "successful"
    if state not in STATES:
        print(f"state must be one of {', '.join(sorted(STATES))}")
        return 2

    s = get_settings()
    if not s.hepaid_webhook_secret:
        print("FAIL: HEPAID_WEBHOOK_SECRET is empty in .env")
        return 1

    payload = {
        "event_id": f"sim_{reference}_{state}",
        "event": f"transfer.{state}",
        "data": {"reference": reference, "status": state},
    }
    body = json.dumps(payload, separators=(",", ":")).encode()

    signature = hmac.new(
        s.hepaid_webhook_secret.encode(), body, hashlib.sha256
    ).hexdigest()

    url = f"{s.public_base_url.rstrip('/')}/webhooks/hepaid"
    print(f"POST {url}")
    print(f"reference: {reference}  state: {state}")

    try:
        resp = httpx.post(
            url,
            content=body,
            headers={"Content-Type": "application/json", "x-hepaid-signature": signature},
            timeout=60,
        )
    except httpx.HTTPError as exc:
        print(f"FAIL: {type(exc).__name__}: {exc}")
        return 1

    print(f"status: {resp.status_code}")
    print(f"body:   {resp.text[:400]}")

    if resp.status_code == 401:
        print("\n401: the app's HEPAID_WEBHOOK_SECRET differs, or was not redeployed")
    elif resp.status_code == 404:
        print("\n404: not deployed - push and redeploy")
    elif '"unmatched"' in resp.text:
        print("\nSignature valid, but no transfer matches that reference.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
