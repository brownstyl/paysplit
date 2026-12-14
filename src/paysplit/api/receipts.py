"""Receipts and statements (FR-23).

A receipt is a JSON view of one movement - the fields a person would need to
prove the payment happened. A statement is the same rows as CSV, for a date
range.

Both read from the ledger, so a statement's total always reconciles with the
transaction history by construction: there is no second copy of the numbers to
drift.
"""

from __future__ import annotations

import csv
import io
import uuid
from datetime import date, datetime, time, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from paysplit.auth.deps import require_verified_user
from paysplit.api.transactions import DIRECTION
from paysplit.db.models import Account, LedgerEntry, User
from paysplit.db.session import get_session

router = APIRouter(tags=["receipts"])


class ReceiptOut(BaseModel):
    movement_id: str
    reference: str | None
    type: str
    direction: str
    amount: int
    currency: str
    description: str | None
    created_at: str
    status: str = "successful"
    issuer: str = "PaySplit"


def _user_account_ids(session: Session, user_id: uuid.UUID) -> list[uuid.UUID]:
    return list(session.scalars(select(Account.id).where(Account.user_id == user_id)))


def _naira(kobo: int) -> str:
    """Format kobo as naira for display, using integer arithmetic.

    `kobo / 100` would introduce a float and can misprint a value like 1005 as
    10.049999. Splitting the integer avoids that entirely.
    """
    whole, remainder = divmod(kobo, 100)
    return f"{whole}.{remainder:02d}"


@router.get("/receipts/{movement_id}", response_model=ReceiptOut)
def get_receipt(
    movement_id: uuid.UUID,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> ReceiptOut:
    account_ids = _user_account_ids(session, user.id)
    if not account_ids:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Receipt not found")

    row = session.execute(
        select(
            LedgerEntry.movement_id,
            LedgerEntry.transaction_type,
            func.max(func.abs(LedgerEntry.amount)).label("amount"),
            func.max(LedgerEntry.currency).label("currency"),
            func.max(LedgerEntry.reference).label("reference"),
            func.max(LedgerEntry.description).label("description"),
            func.max(LedgerEntry.created_at).label("created_at"),
        )
        .where(
            LedgerEntry.movement_id == movement_id,
            LedgerEntry.account_id.in_(account_ids),
        )
        .group_by(LedgerEntry.movement_id, LedgerEntry.transaction_type)
    ).first()

    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Receipt not found")

    return ReceiptOut(
        movement_id=str(row.movement_id),
        reference=row.reference,
        type=row.transaction_type.value,
        direction=DIRECTION.get(row.transaction_type, "internal"),
        amount=int(row.amount),
        currency=row.currency,
        description=row.description,
        created_at=row.created_at.isoformat(),
    )


@router.get("/statements")
def download_statement(
    start: date | None = Query(None),
    end: date | None = Query(None),
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> Response:
    """CSV statement for a date range.

    A plain path rather than `statements.csv`: a dot in a path segment is
    treated as a file extension by some clients and by some routers, which
    produces surprising downloads. The Content-Disposition header sets the
    filename instead.
    """
    account_ids = _user_account_ids(session, user.id)

    query = (
        select(
            LedgerEntry.movement_id,
            LedgerEntry.transaction_type,
            func.max(func.abs(LedgerEntry.amount)).label("amount"),
            func.max(LedgerEntry.currency).label("currency"),
            func.max(LedgerEntry.reference).label("reference"),
            func.max(LedgerEntry.description).label("description"),
            func.max(LedgerEntry.created_at).label("created_at"),
        )
        .where(LedgerEntry.account_id.in_(account_ids))
        .group_by(LedgerEntry.movement_id, LedgerEntry.transaction_type)
        .order_by(func.max(LedgerEntry.created_at))
    )

    if start:
        query = query.where(
            LedgerEntry.created_at >= datetime.combine(start, time.min, timezone.utc)
        )
    if end:
        query = query.where(
            LedgerEntry.created_at <= datetime.combine(end, time.max, timezone.utc)
        )

    rows = session.execute(query).all() if account_ids else []

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "date",
            "movement_id",
            "type",
            "direction",
            "amount_kobo",
            "amount_naira",
            "currency",
            "reference",
            "description",
        ]
    )
    total_in = 0
    total_out = 0

    for r in rows:
        direction = DIRECTION.get(r.transaction_type, "internal")
        if direction == "in":
            total_in += int(r.amount)
        elif direction == "out":
            total_out += int(r.amount)

        writer.writerow(
            [
                r.created_at.isoformat(),
                r.movement_id,
                r.transaction_type.value,
                direction,
                int(r.amount),
                # Display only. The kobo column is the authoritative one; this
                # exists so a human reading the CSV sees naira.
                _naira(int(r.amount)),
                r.currency,
                r.reference or "",
                r.description or "",
            ]
        )

    # Totals come from the same rows just written, so the footer cannot disagree
    # with the body.
    writer.writerow([])
    writer.writerow(["TOTAL IN (kobo)", total_in])
    writer.writerow(["TOTAL OUT (kobo)", total_out])

    filename = f"paysplit-statement-{date.today().isoformat()}.csv"
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
