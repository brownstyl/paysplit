"""Dojah adapter tests.

All pure: no network, no database. The two properties worth locking down are the
ones where a mistake is silent and expensive:

1. **An unknown provider status must never map to APPROVED.** Status vocabularies
   grow. If Dojah adds "verified_manually" tomorrow, the safe default is review,
   not money movement.
2. **A webhook signature that doesn't match must be refused.** This is the only
   thing standing between a forged POST and a user's KYC being marked approved.

Signature tests use a locally computed HMAC, so they prove the adapter's
verification logic without contacting Dojah.
"""

from __future__ import annotations

import hashlib
import hmac

import pytest

from paysplit.providers.base import VerificationState
from paysplit.providers.dojah import DojahProvider, mask

SECRET = "test-webhook-secret"


def provider() -> DojahProvider:
    # Explicit values, so these tests do not depend on .env being configured.
    return DojahProvider(
        app_id="app-id",
        secret_key="api-secret",
        base_url="https://sandbox.dojah.io",
        webhook_secret=SECRET,
    )


# ------------------------------------------------------------ status mapping

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Ongoing", VerificationState.IN_PROGRESS),
        ("pending", VerificationState.PENDING_REVIEW),
        ("Complete", VerificationState.APPROVED),
        ("failed", VerificationState.REJECTED),
        ("Rejected", VerificationState.REJECTED),
        ("Value Mismatch", VerificationState.REJECTED),
    ],
)
def test_known_statuses_map(raw, expected):
    assert DojahProvider._state_from({"verification_status": raw}) is expected


@pytest.mark.parametrize(
    "raw",
    [
        "something_new",
        "",
        "verified_manually",
        "PARTIAL",
        "0",
    ],
)
def test_unknown_status_is_never_approved(raw):
    """The important one. Unknown must never open the money gate."""
    state = DojahProvider._state_from({"verification_status": raw})
    assert state is not VerificationState.APPROVED
    assert state is VerificationState.PENDING_REVIEW


def test_missing_status_key_is_pending_review():
    assert DojahProvider._state_from({}) is VerificationState.PENDING_REVIEW


def test_nested_entity_status_is_read():
    payload = {"entity": {"status": "complete"}}
    assert DojahProvider._state_from(payload) is VerificationState.APPROVED


# ----------------------------------------------------------------- masking

@pytest.mark.parametrize(
    "value,masked",
    [
        ("22222222222", "*******2222"),
        ("70123456789", "*******6789"),
        ("1234", "****"),
        ("12", "**"),
    ],
)
def test_mask_keeps_only_last_four(value, masked):
    assert mask(value) == masked


def test_masked_value_cannot_be_reused():
    """A masked identifier must not contain enough to resubmit."""
    original = "22222222222"
    masked = mask(original)
    assert masked != original
    assert len(masked) == len(original)
    assert not masked.replace("*", "").isdigit() or len(masked.replace("*", "")) == 4


# --------------------------------------------------------------- signatures

def test_valid_hmac_signature_is_accepted():
    body = b'{"verification_status":"Complete","reference_id":"ref_1"}'
    sig = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()

    assert provider().verify_webhook(
        headers={"x-dojah-signature": sig}, body=body
    )


def test_tampered_body_is_refused():
    body = b'{"verification_status":"Complete"}'
    sig = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    tampered = b'{"verification_status":"Complete"} '

    assert not provider().verify_webhook(
        headers={"x-dojah-signature": sig}, body=tampered
    )


def test_wrong_signature_is_refused():
    assert not provider().verify_webhook(
        headers={"x-dojah-signature": "0" * 64}, body=b"{}"
    )


def test_missing_signature_headers_refused():
    assert not provider().verify_webhook(headers={}, body=b"{}")


def test_missing_webhook_secret_refuses_everything():
    """No secret means we cannot verify, so nothing is trusted."""
    p = DojahProvider(
        app_id="a", secret_key="s", base_url="https://x", webhook_secret=""
    )
    body = b"{}"
    sig = hmac.new(b"", body, hashlib.sha256).hexdigest()

    assert not p.verify_webhook(headers={"x-dojah-signature": sig}, body=body)


def test_v2_fallback_uses_sha256_of_secret():
    """The documented fallback when the framework has parsed the body."""
    expected = hashlib.sha256(SECRET.encode()).hexdigest()

    assert provider().verify_webhook(
        headers={"x-dojah-signature-v2": expected}, body=b"anything"
    )


def test_header_lookup_is_case_insensitive():
    body = b"{}"
    sig = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()

    assert provider().verify_webhook(
        headers={"X-Dojah-Signature": sig}, body=body
    )
