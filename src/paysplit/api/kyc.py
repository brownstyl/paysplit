"""KYC routes (FR-04, FR-05).

Flow: set country -> choose BVN or NIN -> submit the number -> provider verdict
-> optional liveness -> KYC approved gates disbursement.

Two rules that make this safe:

- **The identifier is never echoed.** Responses carry a masked form; the audit
  trail carries neither the number nor the verdict reason.
- **Only an explicit provider APPROVED unlocks money.** Anything unrecognised
  becomes pending review, so a provider adding a status can never quietly open
  the gate.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from paysplit.auth.deps import current_user, require_verified_user
from paysplit.db.models import KycStatus, User
from paysplit.db.session import get_session
from paysplit.providers.base import VerificationState
from paysplit.providers.dojah import DojahError, DojahProvider, mask
from paysplit.providers.registry import UnsupportedRegion, for_country
from paysplit.services import audit

router = APIRouter(prefix="/kyc", tags=["kyc"])

log = logging.getLogger("paysplit.kyc")

# Provider state -> stored status. Note that UNRECOGNISED provider states are
# mapped upstream to PENDING_REVIEW, never to APPROVED.
_STATE_TO_STATUS = {
    VerificationState.NOT_STARTED: KycStatus.NOT_STARTED,
    VerificationState.IN_PROGRESS: KycStatus.IN_PROGRESS,
    VerificationState.PENDING_REVIEW: KycStatus.PENDING_REVIEW,
    VerificationState.ACTION_REQUIRED: KycStatus.ACTION_REQUIRED,
    VerificationState.APPROVED: KycStatus.APPROVED,
    VerificationState.REJECTED: KycStatus.REJECTED,
}


class KycStartIn(BaseModel):
    id_type: str = Field(description="bvn or nin", pattern="^(bvn|nin)$")
    id_number: str = Field(min_length=6, max_length=20)


class KycStatusOut(BaseModel):
    kyc_status: str
    provider: str | None
    next_step: str | None


class KycResultOut(KycStatusOut):
    identifier_masked: str
    reference: str | None


class LivenessIn(BaseModel):
    image: str = Field(description="Base64-encoded selfie", min_length=100)


@router.post("/start", response_model=KycResultOut)
def start_verification(
    payload: KycStartIn,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> KycResultOut:
    """Submit a BVN or NIN for verification (FR-04).

    Requires a verified email rather than approved KYC - this is the step that
    *produces* KYC approval, so gating it on approval would be circular.
    """
    if not user.country:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Set your country first (PUT /auth/me/profile) so the right provider is used",
        )

    try:
        provider = for_country(user.country)
    except UnsupportedRegion as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

    try:
        result = provider.start(
            user_ref=str(user.id), id_type=payload.id_type, id_number=payload.id_number
        )
    except DojahError as exc:
        # The identifier is deliberately absent from this message and the log.
        log.warning("kyc start failed for user %s: %s", user.id, exc)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc

    new_status = _STATE_TO_STATUS[result.state]

    # Never downgrade an already-approved identity on an ambiguous result.
    # Only an explicit rejection may revoke approval. Without this, re-running a
    # lookup whose status we don't recognise would silently lock a verified user
    # out of money movement - which is exactly what happened with "pending_review"
    # being written over an approved account.
    if user.kyc_status is KycStatus.APPROVED and new_status is not KycStatus.REJECTED:
        new_status = KycStatus.APPROVED

    user.kyc_status = new_status
    user.kyc_provider = provider.name
    # Keep the previous reference if the provider did not supply one; the webhook
    # matches on this field, so overwriting it with None breaks reconciliation.
    user.kyc_reference = result.reference or user.kyc_reference
    # Recorded without the identifier: "user X started a bvn check" is auditable
    # without turning the audit table into a store of BVNs.
    audit.record(
        session,
        user_id=user.id,
        action="kyc.started",
        entity_type="user",
        entity_id=str(user.id),
        detail=f"provider: {provider.name}, id_type: {payload.id_type}, "
        f"outcome: {result.state.value}",
    )
    session.commit()

    return KycResultOut(
        kyc_status=user.kyc_status.value,
        provider=provider.name,
        next_step=_next_step(user.kyc_status),
        identifier_masked=mask(payload.id_number),
        reference=user.kyc_reference,
    )


@router.get("/status", response_model=KycStatusOut)
def kyc_status(
    user: User = Depends(current_user),
) -> KycStatusOut:
    return KycStatusOut(
        kyc_status=user.kyc_status.value,
        provider=user.kyc_provider,
        next_step=_next_step(user.kyc_status),
    )


@router.post("/liveness", response_model=KycStatusOut)
def liveness_check(
    payload: LivenessIn,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> KycStatusOut:
    """Submit a selfie for a liveness check.

    A pass does not by itself approve the account: identity must already be
    approved, because liveness proves a face is present, not that it belongs to
    the BVN holder. The order matters and is enforced here rather than documented.
    """
    try:
        provider = for_country(user.country)
    except UnsupportedRegion as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

    if not isinstance(provider, DojahProvider):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Liveness is not configured for your region",
        )

    if user.kyc_status is not KycStatus.APPROVED:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Complete identity verification (BVN or NIN) before the liveness check",
        )

    try:
        result = provider.liveness(image_b64=payload.image)
    except DojahError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc

    if not result.passed:
        user.kyc_status = KycStatus.ACTION_REQUIRED
        session.commit()
        return KycStatusOut(
            kyc_status=user.kyc_status.value,
            provider=provider.name,
            next_step="Liveness check did not pass. Try again in better lighting.",
        )

    audit.record(
        session,
        user_id=user.id,
        action="kyc.liveness_passed",
        entity_type="user",
        entity_id=str(user.id),
    )
    session.commit()

    return KycStatusOut(
        kyc_status=user.kyc_status.value,
        provider=provider.name,
        next_step=None,
    )


def _next_step(kyc: KycStatus) -> str | None:
    return {
        KycStatus.NOT_STARTED: "Submit your BVN or NIN to start verification.",
        KycStatus.IN_PROGRESS: "Verification in progress.",
        KycStatus.PENDING_REVIEW: "Under review. You will be notified.",
        KycStatus.ACTION_REQUIRED: "Complete the outstanding step (liveness or retry).",
        KycStatus.APPROVED: None,
        KycStatus.REJECTED: "Verification failed. Check your details and try again.",
        KycStatus.REVERIFICATION_REQUIRED: "Verification must be repeated.",
    }.get(kyc)
