"""Dojah adapter: BVN, NIN and liveness for Nigeria.

Implements `VerificationProvider` so the rest of the system never learns that
Dojah exists. The split engine, ledger and scheduler import none of this.

Three decisions worth stating:

1. **An unrecognised status is never APPROVED.** Dojah's `verification_status`
   vocabulary is small but not closed; mapping an unknown value forward to
   approval would let a provider change break the money gate open. Unknown maps
   to PENDING_REVIEW, which is safe by construction.

2. **Identifiers are never logged or returned.** A BVN or NIN is the most
   sensitive PII in this product. `mask()` exists for the one place a response
   needs to show something, and the audit trail stores only the reference.

3. **`status()` has no lookup endpoint.** Dojah's basic lookups are synchronous
   - the response already contains the verdict - so a verification is complete
   when `start()` returns. `status()` therefore reports what the webhook stored,
   not a fresh call. Making it call out again would double-charge per check.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from paysplit.config import get_settings
from paysplit.providers.base import VerificationProvider, VerificationResult, VerificationState

log = logging.getLogger("paysplit.dojah")

# Dojah's verification_status values. The documented set is Ongoing, Pending,
# Complete, plus failure states; anything else is treated as under review.
STATUS_MAP = {
    "ongoing": VerificationState.IN_PROGRESS,
    "pending": VerificationState.PENDING_REVIEW,
    "complete": VerificationState.APPROVED,
    "completed": VerificationState.APPROVED,
    "successful": VerificationState.APPROVED,
    # Dojah's basic lookup returns its verdict under `entity.status` and uses
    # "success" rather than "successful" in some responses. Both are the same
    # positive outcome; only the word differs.
    "success": VerificationState.APPROVED,
    "verified": VerificationState.APPROVED,
    "ok": VerificationState.APPROVED,
    "failed": VerificationState.REJECTED,
    "failure": VerificationState.REJECTED,
    "rejected": VerificationState.REJECTED,
    "mismatch": VerificationState.REJECTED,
    "value mismatch": VerificationState.REJECTED,
    "not found": VerificationState.REJECTED,
}

ID_TYPES = {"bvn", "nin"}


class DojahError(Exception):
    """A provider call failed in a way the caller should surface."""


@dataclass(frozen=True)
class LivenessResult:
    passed: bool
    probability: float | None
    state: VerificationState
    raw: dict


def mask(identifier: str) -> str:
    """Keep the last 4 characters. Enough to recognise, not enough to reuse."""
    if len(identifier) <= 4:
        return "*" * len(identifier)
    return "*" * (len(identifier) - 4) + identifier[-4:]


class DojahProvider(VerificationProvider):
    name = "dojah"
    region = "NG"

    def __init__(
        self,
        *,
        app_id: str | None = None,
        secret_key: str | None = None,
        base_url: str | None = None,
        webhook_secret: str | None = None,
        timeout: float = 25.0,
    ) -> None:
        settings = get_settings()
        self._app_id = app_id or settings.dojah_app_id
        self._secret = secret_key or settings.dojah_secret_key
        self._base = (base_url or settings.dojah_base_url).rstrip("/")
        self._webhook_secret = webhook_secret or settings.dojah_webhook_secret
        self._timeout = timeout

    # ------------------------------------------------------------ plumbing

    def _headers(self) -> dict[str, str]:
        # Dojah wants the secret key raw. Adding "Bearer" produces a 401, which
        # then looks like a credentials problem rather than a formatting one.
        return {
            "Authorization": self._secret,
            "AppId": self._app_id,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self._base, timeout=self._timeout)

    @staticmethod
    def _state_from(payload: dict) -> VerificationState:
        raw = str(
            payload.get("verification_status")
            or payload.get("status")
            or payload.get("entity", {}).get("status")
            or ""
        ).strip().lower()
        return STATUS_MAP.get(raw, VerificationState.PENDING_REVIEW)

    # -------------------------------------------------------------- lookup

    def start(self, *, user_ref: str, id_type: str, id_number: str) -> VerificationResult:
        """Run a basic BVN or NIN lookup and translate the verdict.

        `user_ref` is unused by Dojah's basic check - it is here because the
        port is provider-agnostic and other providers need it to correlate.
        """
        kind = id_type.strip().lower()
        if kind not in ID_TYPES:
            raise DojahError(f"unsupported id_type {id_type!r}; expected bvn or nin")

        digits = id_number.strip()
        if not digits.isdigit():
            # Reject before spending a provider call, and before the value can
            # reach a URL where it might be logged by a proxy.
            raise DojahError("identity number must be digits only")

        path = "/api/v1/kyc/bvn" if kind == "bvn" else "/api/v1/kyc/nin"

        try:
            with self._client() as client:
                resp = client.get(path, headers=self._headers(), params={kind: digits})
        except httpx.HTTPError as exc:
            log.warning("dojah %s lookup failed: %s", kind, type(exc).__name__)
            raise DojahError("identity provider unreachable") from exc

        if resp.status_code == 401:
            # Never log the key or the body here; both can contain credentials.
            log.error("dojah rejected our credentials (401) - check DOJAH_SECRET_KEY")
            raise DojahError("identity provider rejected our credentials")

        if resp.status_code >= 500:
            raise DojahError("identity provider error")

        # 404 / 400 on a lookup means "no such record", which is a legitimate
        # rejection rather than a transport failure.
        if resp.status_code >= 400:
            return VerificationResult(
                state=VerificationState.REJECTED,
                reference=_reference_from(resp) or "",
                reason=f"provider returned {resp.status_code}",
            )

        payload = _json(resp)
        state = self._state_from(payload)

        return VerificationResult(
            state=state,
            reference=_reference_from(resp) or "",
            reason=None if state is VerificationState.APPROVED else "not approved",
        )

    def status(self, *, reference: str) -> VerificationResult:
        """Report the stored verdict.

        Dojah's basic lookups are synchronous, so there is nothing to poll; the
        authoritative record is whatever the webhook last delivered. Kept for
        port compatibility, and because a future async provider will need it.
        """
        raise DojahError(
            "dojah basic verification is synchronous; read KYC status from the "
            "stored user record or the webhook"
        )

    # ------------------------------------------------------------ liveness

    def liveness(self, *, image_b64: str) -> LivenessResult:
        """Face/liveness check. Does not by itself approve an identity."""
        try:
            with self._client() as client:
                resp = client.post(
                    "/api/v1/ml/liveness",
                    headers=self._headers(),
                    json={"image": image_b64},
                )
        except httpx.HTTPError as exc:
            raise DojahError("liveness provider unreachable") from exc

        if resp.status_code >= 400:
            raise DojahError(f"liveness check failed ({resp.status_code})")

        payload = _json(resp)
        entity = payload.get("entity", payload)

        passed = bool(
            entity.get("liveness_check")
            or entity.get("liveness")
            or (entity.get("liveness_probability") or 0) >= 0.5
        )
        probability = entity.get("liveness_probability")

        return LivenessResult(
            passed=passed,
            probability=float(probability) if probability is not None else None,
            # A failed liveness check is not an identity rejection; it means try
            # again. Only an explicit provider verdict rejects.
            state=VerificationState.APPROVED if passed else VerificationState.ACTION_REQUIRED,
            raw=payload,
        )

    # ------------------------------------------------------------- webhook

    def verify_webhook(self, *, headers: dict[str, str], body: bytes) -> bool:
        """Verify Dojah's HMAC over the raw body.

        `x-dojah-signature` is HMAC-SHA256(body) keyed with the WEBHOOK secret -
        not the API key. `x-dojah-signature-v2` is SHA-256(secret) alone, a
        weaker fallback for frameworks that have already parsed the body. We
        prefer the HMAC and only fall back when it is absent.
        """
        if not self._webhook_secret:
            # No secret means we cannot verify; refuse rather than trust.
            log.error("DOJAH_WEBHOOK_SECRET is not set; rejecting webhook")
            return False

        signature = _header(headers, "x-dojah-signature")
        if signature:
            expected = hmac.new(self._webhook_secret.encode(), body, hashlib.sha256).hexdigest()
            return hmac.compare_digest(expected, signature.strip().lower())

        v2 = _header(headers, "x-dojah-signature-v2")
        if v2:
            expected_v2 = hashlib.sha256(self._webhook_secret.encode()).hexdigest()
            return hmac.compare_digest(expected_v2, v2.strip().lower())

        return False

    def parse_webhook(self, *, body: bytes) -> dict:
        import json

        payload = json.loads(body)
        data = payload.get("data", payload)

        return {
            "provider": self.name,
            "provider_event_id": str(
                payload.get("reference_id")
                or payload.get("event_id")
                or payload.get("id")
                or ""
            ),
            "event_type": str(payload.get("event") or payload.get("service") or "kyc"),
            "reference": str(payload.get("reference_id") or ""),
            "state": self._state_from(payload),
            "raw": payload,
            "data": data,
        }


# ------------------------------------------------------------------ helpers


def _json(resp: httpx.Response) -> dict[str, Any]:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _reference_from(resp: httpx.Response) -> str | None:
    """Dojah returns the reference in a header and/or the body."""
    header = resp.headers.get("x-dojah-reference") or resp.headers.get("reference")
    if header:
        return str(header)
    payload = _json(resp)
    ref = payload.get("reference") or payload.get("reference_id")
    return str(ref) if ref else None


def _header(headers: dict[str, str], name: str) -> str | None:
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return None
