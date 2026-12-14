"""Probe the HePaid sandbox for its real endpoints.

We guessed endpoint paths. This asks the service instead.

    uv run python scripts/check_hepaid.py

Only sends GETs — it never moves money. It prints status codes and, for
successful JSON responses, a short body preview. It never prints your key.

If any path returns an OpenAPI document, that document is the source of truth:
endpoints, payload shapes, auth scheme. Paste it and the adapter can be made
correct in one edit.
"""

from __future__ import annotations

import json
import sys

import httpx

from paysplit.config import get_settings

# Ordered by how likely it is to reveal the API surface.
CANDIDATES = [
    "/openapi.json",
    "/v1/openapi.json",
    "/api/openapi.json",
    "/docs",
    "/v1/docs",
    "/swagger.json",
    "/",
    "/v1",
    "/health",
    "/v1/health",
    "/api/v1/health",
]


def main() -> None:
    settings = get_settings()
    base = (settings.hepaid_base_url or "").rstrip("/")
    key = settings.hepaid_key

    if not base:
        print("HEPAID_BASE_URL is empty")
        sys.exit(1)
    if not key:
        print("HEPAID_KEY is empty")
        sys.exit(1)

    print(f"base:   {base}")
    print(f"key:    set ({len(key)} chars, prefix {key[:8]}...)")
    print(f"secret: {'set' if settings.hepaid_webhook_secret else 'NOT SET - webhooks will 401'}")
    print()

    found_docs = False

    with httpx.Client(timeout=15.0, follow_redirects=True) as client:
        for path in CANDIDATES:
            url = f"{base}{path}"
            for auth in (False, True):
                label = "auth" if auth else "anon"
                headers = {"Authorization": f"Bearer {key}"} if auth else {}
                try:
                    resp = client.get(url, headers=headers)
                except httpx.HTTPError as exc:
                    print(f"{label:4} GET {path:22} ERROR {type(exc).__name__}: {exc}")
                    continue

                ctype = resp.headers.get("content-type", "").split(";")[0]
                print(f"{label:4} GET {path:22} {resp.status_code} {ctype}")

                # A 200 with JSON on a docs path is the prize.
                if resp.status_code == 200 and "json" in ctype and not found_docs:
                    found_docs = True
                    body = resp.text
                    print("\n--- body preview ---")
                    print(body[:2000])
                    print("--- end preview ---\n")

    print()
    if not found_docs:
        print("No OpenAPI document found at the guessed paths.")
        print("Next step: open the HePaid docs in a browser and copy the endpoint")
        print("list; the adapter is one file and can be corrected in a single edit.")


if __name__ == "__main__":
    main()
