"""Send a correctly-signed Dojah webhook to your own API.

    uv run python scripts/simulate_dojah_webhook.py <reference_id> [Complete|failed]

Why this exists: waiting for Dojah to fire a real event means debugging a
signature failure through their dashboard. This signs locally with the same
secret the app will verify against, so a 200 proves the whole path - signature,
event record, user lookup by kyc_reference, status update - without involving
the provider at all.

Never prints the secret. Prints the response, which is what tells you which of
the three outcomes occurred.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys

import httpx

from paysplit.config import get_settings


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: uv run python scripts/simulate_dojah_webhook.py <reference_id> [Complete|failed]")
        return 2

    reference = sys.argv[1]
    outcome = sys.argv[2] if len(sys.argv) > 2 else "Complete"

    s = get_settings()
    if not s.dojah_webhook_secret:
        print("FAIL: DOJAH_WEBHOOK_SECRET is empty in .env")
        print("      copy it from Dojah dashboard -> Developers -> Webhooks -> eye icon")
        return 1

    payload = {
        "verification_status": outcome,
        "reference_id": reference,
        "data": {
            "government_data": {"status": outcome == "Complete"},
        },
    }
    # Same serialisation the app will hash: compact, no trailing newline.
    body = json.dumps(payload, separators=(",", ":")).encode()

    signature = hmac.new(
        s.dojah_webhook_secret.encode(), body, hashlib.sha256
    ).hexdigest()

    url = f"{s.public_base_url.rstrip('/')}/webhooks/dojah"
    print(f"POST {url}")
    print(f"reference: {reference}  outcome: {outcome}")
    print(f"secret: set ({len(s.dojah_webhook_secret)} chars)")
    print()

    try:
        resp = httpx.post(
            url,
            content=body,
            headers={
                "Content-Type": "application/json",
                "x-dojah-signature": signature,
            },
            timeout=60,  # Render free tier cold start
        )
    except httpx.HTTPError as exc:
        print(f"FAIL: {type(exc).__name__}: {exc}")
        return 1

    print(f"status: {resp.status_code}")
    print(f"body:   {resp.text[:400]}")

    if resp.status_code == 401:
        print("\n401 means the signature did not match:")
        print("  - the app's DOJAH_WEBHOOK_SECRET differs from this script's .env value")
        print("  - or the deployed env var was never set / not redeployed")
    elif resp.status_code == 404:
        print("\n404 means the route isn't deployed yet - push and redeploy.")
    elif resp.status_code == 200 and '"unmatched"' in resp.text:
        print("\nSignature was valid but no user has that kyc_reference.")
        print("Run POST /kyc/start first; the reference is stored on the user row.")
    elif resp.status_code == 200:
        print("\nWorking. Check GET /kyc/status to see the updated status.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
