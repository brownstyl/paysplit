"""Provider webhooks.

The rules for this endpoint, in order of importance:

1. Verify the signature before reading the body as meaningful data.
2. Record the event with its provider id and let a unique constraint reject
   duplicates. Do this *before* acting, so a replayed event is a no-op.
3. Never trust the payload's amount. Look up our own record by reference and
   use the amount we stored.

Step 3 matters because a signed webhook is still just data from outside: if the
payload says a 5,000 kobo transfer settled 500,000 kobo, we settle our 5,000.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from paysplit.db.models import SalaryPayment, Transfer, TransferStatus, WebhookEvent
from paysplit.db.session import get_session
from paysplit.providers.base import PaymentProvider, TransferState
from paysplit.providers.hepaid import HePaidProvider
from paysplit.services.split_service import settle_transfer

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def get_payment_provider() -> PaymentProvider:
    return HePaidProvider()


@router.post("/hepaid", status_code=status.HTTP_200_OK)
async def hepaid_webhook(
    request: Request,
    session: Session = Depends(get_session),
    provider: PaymentProvider = Depends(get_payment_provider),
) -> dict[str, str]:
    body = await request.body()

    if not provider.verify_webhook(headers=dict(request.headers), body=body):
        # Unauthenticated callbacks can move money, so they are refused rather
        # than processed and reviewed later.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid signature")

    try:
        event = provider.parse_webhook(body=body)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Malformed payload") from exc

    record = WebhookEvent(
        provider=event["provider"],
        provider_event_id=event["provider_event_id"],
        event_type=event["event_type"],
        payload=json.dumps(event["raw"], separators=(",", ":")),
    )
    session.add(record)
    try:
        session.flush()
    except IntegrityError:
        # Already seen. Acknowledge with 200 so the provider stops retrying,
        # but do nothing else: the work was done the first time.
        session.rollback()
        return {"status": "duplicate"}

    reference = event["reference"]

    transfer = session.scalars(
        select(Transfer).where(Transfer.provider_reference == reference)
    ).first()
    if transfer is not None:
        settle_transfer(
            session,
            transfer=transfer,
            state=event["state"],
            reason=event["raw"].get("failure_reason"),
        )
        record.processed_at = _utcnow()

    else:
        salary = session.scalars(
            select(SalaryPayment).where(SalaryPayment.provider_reference == reference)
        ).first()
        if salary is not None:
            # Confirmation only. Deposits are created by intake code that knows
            # which user the money belongs to; a webhook payload cannot tell us
            # that, and inventing an owner from untrusted input would let anyone
            # who can forge a reference create money for an arbitrary account.
            salary.confirmed = True
            record.processed_at = _utcnow()

    # One commit for the whole handler. Recording the event and acting on it
    # either both happen or neither does, so an event cannot be marked seen
    # while the transfer it describes was never settled.
    session.commit()
    return {"status": "processed" if record.processed_at else "unmatched"}


def _utcnow():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)
