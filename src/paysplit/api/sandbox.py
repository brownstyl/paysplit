"""Sandbox endpoints.

These stand in for the three provider callbacks the assessment's sandboxes
would normally make: "the email was verified", "KYC was approved", "a salary
landed". Without them the API cannot be driven end to end, because nothing in
the system would ever create a confirmed salary or approve a user.

They are gated on `SANDBOX_MODE`. That gate is the whole safety story, so:
- it is off by default
- it is enabled explicitly on the deployed demo
- these endpoints act only on the **caller's own** account, so being enabled
  does not let one user touch another's money

The ledger is real in every case. A sandbox pay-in posts `platform -> salary`
like any other incoming payment, so the balances and the split downstream are
the same code paths as production.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from paysplit.auth.deps import current_user
from paysplit.config import get_settings
from paysplit.db.models import KycStatus, SalaryPayment, SplitExecution, User
from paysplit.db.session import get_session
from paysplit.providers.base import PaymentProvider
from paysplit.providers.hepaid import HePaidProvider
from paysplit.services.accounts import ensure_salary_account, new_reference
from paysplit.services.deposits import record_deposit
from paysplit.services import ratelimit

router = APIRouter(prefix="/sandbox", tags=["sandbox"])


def require_sandbox() -> None:
    if not get_settings().sandbox_mode:
        # 404, not 403: when the flag is off these routes should not appear to
        # exist at all.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


class PayInIn(BaseModel):
    amount: int = Field(gt=0, le=1_000_000_000, description="Kobo")
    run_split: bool = True


class PayInOut(BaseModel):
    salary_reference: str
    amount: int
    salary_balance: int
    split_status: str | None = None
    allocated_total: int | None = None
    remaining: int | None = None
    # Set when the deposit was recorded but not auto-split, e.g. the cycle
    # already had an automatic split. The money is safe and can be run
    # manually.
    unallocated_reason: str | None = None


def get_payment_provider() -> PaymentProvider:
    return HePaidProvider()


@router.post("/verify-email", dependencies=[Depends(require_sandbox)])
def verify_email(
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
) -> dict[str, str]:
    """Stand-in for clicking the link in the verification email."""
    user.email_verified = True
    session.commit()
    return {"status": "verified", "email": user.email}


@router.post("/kyc/approve", dependencies=[Depends(require_sandbox)])
def approve_kyc(
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
) -> dict[str, str]:
    """Stand-in for the provider's verification webhook."""
    if not user.email_verified:
        raise HTTPException(status.HTTP_409_CONFLICT, "Verify your email first")

    user.kyc_status = KycStatus.APPROVED
    user.kyc_provider = "sandbox"
    session.commit()

    # KYC approval is what unlocks the dedicated account in the real flow. Try
    # the payment provider for a real virtual account; fall back to a local one
    # if it is unreachable, so approval never fails on a provider outage.
    from paysplit.providers.hepaid import HePaidProvider
    from paysplit.services.accounts import provision_salary_account

    provision_salary_account(session, user, provider=HePaidProvider())
    session.commit()

    # Verification result is an FR-24 event. Best-effort: the status is already
    # stored, so mail cannot undo it.
    try:
        from paysplit.services import notifications

        notifications.verification_approved(user=user)
    except Exception:  # pragma: no cover
        pass

    return {"status": "approved"}


@router.post("/pay-in", response_model=PayInOut, dependencies=[Depends(require_sandbox)])
def pay_in(
    payload: PayInIn,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
    provider: PaymentProvider = Depends(get_payment_provider),
) -> PayInOut:
    """Simulate salary landing in the user's collection account.

    Mirrors what the real webhook does: record the payment, post the ledger
    movement, then (optionally) run the split.
    """
    # Even a sandbox pay-in gets a limit: it writes a real ledger movement, so
    # an authenticated user looping it would inflate their own balance endlessly.
    ratelimit.enforce("payin", str(user.id))

    if user.kyc_status is not KycStatus.APPROVED:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "KYC must be approved before salary can arrive"
        )

    salary_account = ensure_salary_account(session, user)

    reference = new_reference("sandbox_payin")
    cycle = datetime.now(timezone.utc).strftime("%Y-%m")

    result = record_deposit(
        session,
        user=user,
        provider_reference=reference,
        amount=payload.amount,
        pay_cycle=cycle,
        provider=provider,
        run_split=payload.run_split,
        description="Sandbox salary pay-in",
    )

    if result.duplicate:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Duplicate deposit reference")

    session.commit()

    from paysplit.ledger.ledger import balance

    execution = result.execution
    return PayInOut(
        salary_reference=reference,
        amount=payload.amount,
        salary_balance=balance(session, salary_account.id),
        split_status=execution.status.value if execution else None,
        allocated_total=execution.allocated_total if execution else None,
        remaining=execution.remaining if execution else None,
        unallocated_reason=result.unallocated_reason,
    )
