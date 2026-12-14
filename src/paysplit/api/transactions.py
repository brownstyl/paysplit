"""Transaction history.

Everything here already exists as ledger entries. This module only makes it
readable, and it does so without duplicating any amount.

The important detail: a movement has at least two ledger entries - one debit and
one credit - because that is what makes it balance. A wallet allocation touches
two of the user's own accounts (salary out, wallet in), so naively listing
entries would show the same money twice. Grouping by `movement_id` collapses it
back to one row per movement, which is what a "transaction" means to a user.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from paysplit.auth.deps import require_verified_user
from paysplit.db.models import Account, LedgerEntry, TransactionType, User
from paysplit.db.session import get_session

router = APIRouter(prefix="/transactions", tags=["transactions"])


class TransactionOut(BaseModel):
    movement_id: str
    type: str
    direction: str          # in | out | internal
    amount: int             # kobo, always positive
    currency: str
    reference: str | None
    description: str | None
    created_at: str


class TransactionPage(BaseModel):
    items: list[TransactionOut]
    total: int
    limit: int
    offset: int


# Direction is a property of the movement type, not of the sign of a single
# entry: a wallet allocation has a positive entry too, but the money has not
# arrived from outside.
DIRECTION = {
    TransactionType.SALARY_RECEIVED: "in",
    TransactionType.WALLET_ALLOCATION: "internal",
    TransactionType.BENEFICIARY_TRANSFER: "out",
    TransactionType.WALLET_TO_SALARY: "internal",
    TransactionType.FEE: "out",
    TransactionType.REFUND: "in",
    TransactionType.REVERSAL: "in",
}


def _user_account_ids(session: Session, user_id: uuid.UUID) -> list[uuid.UUID]:
    return list(
        session.scalars(select(Account.id).where(Account.user_id == user_id))
    )


@router.get("", response_model=TransactionPage)
def list_transactions(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    tx_type: str | None = Query(None, description="Filter, e.g. salary_received"),
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> TransactionPage:
    account_ids = _user_account_ids(session, user.id)
    if not account_ids:
        return TransactionPage(items=[], total=0, limit=limit, offset=offset)

    # One row per movement. max(abs(amount)) is safe because every posted
    # movement carries the same magnitude on both sides - that is what keeps it
    # balanced - so any entry's magnitude is the movement's amount.
    base = (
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
    )

    if tx_type:
        try:
            wanted = TransactionType(tx_type)
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"Unknown transaction type {tx_type!r}",
            ) from exc
        base = base.where(LedgerEntry.transaction_type == wanted)

    # Total counts movements, not entries, so pagination is honest.
    total = session.scalar(
        select(func.count()).select_from(base.subquery())
    ) or 0

    rows = session.execute(
        base.order_by(func.max(LedgerEntry.created_at).desc())
        .limit(limit)
        .offset(offset)
    ).all()

    items = [
        TransactionOut(
            movement_id=str(r.movement_id),
            type=r.transaction_type.value,
            direction=DIRECTION.get(r.transaction_type, "internal"),
            amount=int(r.amount),
            currency=r.currency,
            reference=r.reference,
            description=r.description,
            created_at=r.created_at.isoformat(),
        )
        for r in rows
    ]

    return TransactionPage(items=items, total=total, limit=limit, offset=offset)


@router.get("/{movement_id}", response_model=TransactionOut)
def get_transaction(
    movement_id: uuid.UUID,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> TransactionOut:
    """A single movement, scoped to the caller's own accounts.

    Scoping is what prevents this becoming an enumeration hole: a movement id
    belonging to somebody else returns 404, not their transaction.
    """
    account_ids = _user_account_ids(session, user.id)
    if not account_ids:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Transaction not found")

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
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Transaction not found")

    return TransactionOut(
        movement_id=str(row.movement_id),
        type=row.transaction_type.value,
        direction=DIRECTION.get(row.transaction_type, "internal"),
        amount=int(row.amount),
        currency=row.currency,
        reference=row.reference,
        description=row.description,
        created_at=row.created_at.isoformat(),
    )
