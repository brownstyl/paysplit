"""HePaid payments adapter.

Implements the PaymentProvider port against the HePaid sandbox. The exact
endpoint paths and payload shapes are deliberately isolated here: if HePaid
changes a field name, this file changes and nothing else does.

The key comes from the environment. It is never logged, never returned in a
response, and never written to the repo.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import httpx

from paysplit.config import get_settings
from paysplit.providers.base import (
    PaymentProvider,
    TransferResult,
    TransferState,
    VirtualAccount,
)

STATE_MAP = {
    "pending": TransferState.PENDING,
    "processing": TransferState.PENDING,
    "queued": TransferState.PENDING,
    "successful": TransferState.SUCCESS,
    "success": TransferState.SUCCESS,
    "completed": TransferState.SUCCESS,
    "failed": TransferState.FAILED,
    "declined": TransferState.FAILED,
    "reversed": TransferState.FAILED,
}


class HePaidProvider(PaymentProvider):
    name = "hepaid"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        webhook_secret: str | None = None,
        timeout: float = 20.0,
    ) -> None:
        # Read through settings, not os.environ[...]: a missing key must not
        # raise KeyError at construction time. Every endpoint that depends on the
        # payment provider would 500 before doing anything, which looks like a
        # broken route rather than a missing config value.
        settings = get_settings()
        self._api_key = api_key if api_key is not None else settings.hepaid_key
        self._base_url = (base_url or settings.hepaid_base_url or "").rstrip("/")
        self._webhook_secret = (
            webhook_secret if webhook_secret is not None else settings.hepaid_webhook_secret
        )
        self._timeout = timeout

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self._base_url, timeout=self._timeout)

    @staticmethod
    def _state(raw: dict[str, Any]) -> TransferState:
        status = str(raw.get("status") or raw.get("state") or "").lower()
        # Anything we don't recognise is UNCERTAIN, never FAILED. Treating an
        # unknown state as a failure is how you retry a payment that succeeded.
        return STATE_MAP.get(status, TransferState.UNCERTAIN)

    def create_virtual_account(
        self, *, user_ref: str, name: str, email: str
    ) -> VirtualAccount:
        with self._client() as client:
            resp = client.post(
                "/v1/virtual-accounts",
                headers=self._headers(),
                json={"customer_reference": user_ref, "name": name, "email": email},
            )
            resp.raise_for_status()
            data = resp.json().get("data", resp.json())

        return VirtualAccount(
            account_number=str(data["account_number"]),
            account_name=str(data.get("account_name", name)),
            bank_name=str(data.get("bank_name", "")),
            provider_reference=str(data["reference"]),
        )

    def pay_in(self, *, account_ref: str, amount: int, reference: str) -> TransferResult:
        with self._client() as client:
            resp = client.post(
                "/v1/sandbox/pay-ins",
                headers=self._headers(idempotency_key=reference),
                json={
                    "account_reference": account_ref,
                    "amount": amount,
                    "currency": "NGN",
                    "reference": reference,
                },
            )
            resp.raise_for_status()
            data = resp.json().get("data", resp.json())

        return TransferResult(
            provider_reference=str(data["reference"]),
            state=self._state(data),
            raw=data,
        )

    def transfer(
        self,
        *,
        amount: int,
        account_number: str,
        bank_code: str,
        account_name: str,
        narration: str,
        idempotency_key: str,
    ) -> TransferResult:
        with self._client() as client:
            resp = client.post(
                "/v1/transfers",
                headers=self._headers(idempotency_key=idempotency_key),
                json={
                    "amount": amount,
                    "currency": "NGN",
                    "account_number": account_number,
                    "bank_code": bank_code,
                    "account_name": account_name,
                    "narration": narration,
                },
            )
            # A 4xx that is not a timeout means the request is bad, not that it
            # is unknown. Callers must not retry those.
            resp.raise_for_status()
            data = resp.json().get("data", resp.json())

        return TransferResult(
            provider_reference=str(data["reference"]),
            state=self._state(data),
            raw=data,
        )

    def verify_webhook(self, *, headers: dict[str, str], body: bytes) -> bool:
        if not self._webhook_secret:
            # No secret configured means we cannot verify, so we refuse rather
            # than accept unauthenticated callbacks that move money.
            return False
        supplied = _get_header(headers, "x-hepaid-signature")
        if not supplied:
            return False
        expected = hmac.new(
            self._webhook_secret.encode(), body, hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, supplied.lower())

    def parse_webhook(self, *, body: bytes) -> dict:
        import json

        payload = json.loads(body)
        data = payload.get("data", payload)
        return {
            "provider": self.name,
            "provider_event_id": str(
                payload.get("event_id") or payload.get("id") or data.get("reference")
            ),
            "event_type": str(payload.get("event") or payload.get("type") or "unknown"),
            "reference": str(
                data.get("reference") or data.get("payment_reference") or ""
            ),
            "state": self._state(data),
            "raw": payload,
        }


def _get_header(headers: dict[str, str], name: str) -> str | None:
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return None
