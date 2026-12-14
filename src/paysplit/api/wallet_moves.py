"""Moving money from a wallet back to the salary account (FR-11).

Internal movement, not a payment: both accounts belong to the same user, so the
money does not leave the platform and no provider is called. That distinction
matters for both the ledger entry type and the transaction history display.

Idempotency is by client-supplied reference. Without one, a retried request
would move the money twice - the balance check would pass twice, because the
first move leaves enough behind.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit.auth.deps import require_kyc_approved
from paysplit.db.models import (
    Account,
    AccountKind,
    LedgerEntry,
    TransactionType,
    User,
    Wallet,
)
from paysplit.db.session import get_session
from paysplit.services import audit
from paysplit.ledger.ledger import (
    InsufficientBalance,
    Posting,
    balance,
    balance_for_update,
    post_movement,
)

router = APIRouter(prefix="/wallets", tags=["wallets"])


class MoveIn(BaseModel):
    amount: int = Field(gt=0, description="Kobo")
    idempotency_key: str = Field(
        min_length=8,
        max_length=100,
        description="Client-generated. A repeat with the same key is a no-op.",
    )


class MoveOut(BaseModel):
    movement_id: str
    amount: int
    wallet_balance: int
    salary_balance: int
    replayed: bool


@router.post("/{wallet_id}/move-to-salary", response_model=MoveOut)
def move_to_salary(
    wallet_id: uuid.UUID,
    payload: MoveIn,
    session: Session = Depends(get_session),
    # Moves money, so KYC-approved rather than merely verified.
    user: User = Depends(require_kyc_approved),
) -> MoveOut:
    wallet = session.get(Wallet, wallet_id)
    if wallet is None or wallet.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Wallet not found")

    salary_account = session.scalars(
        select(Account).where(
            Account.user_id == user.id, Account.kind == AccountKind.SALARY
        )
    ).first()
    if salary_account is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "No salary account on this user"
        )

    # Replay check before any money moves. Scoped to the user so one user's key
    # cannot collide with another's.
    existing = session.scalars(
        select(LedgerEntry).where(
            LedgerEntry.reference == f"wallet_move:{payload.idempotency_key}",
            LedgerEntry.account_id == wallet.account_id,
        )
    ).first()
    if existing is not None:
        return MoveOut(
            movement_id=str(existing.movement_id),
            amount=payload.amount,
            wallet_balance=balance(session, wallet.account_id),
            salary_balance=balance(session, salary_account.id),
            replayed=True,
        )

    # Lock the wallet before checking its balance, so two concurrent moves can't
    # both see enough money and both take it.
    try:
        available = balance_for_update(session, wallet.account_id)
    except Exception as exc:  # pragma: no cover - defensive
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from exc

    if available < payload.amount:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Wallet holds {available}, cannot move {payload.amount}",
        )

    try:
        movement = post_movement(
            session,
            transaction_type=TransactionType.WALLET_TO_SALARY,
            reference=f"wallet_move:{payload.idempotency_key}",
            description=f"Move from wallet {wallet.name} to salary account",
            postings=[
                Posting(account_id=wallet.account_id, amount=-payload.amount),
                Posting(account_id=salary_account.id, amount=payload.amount),
            ],
        )
        audit.record(
            session,
            user_id=user.id,
            action="wallet.moved_to_salary",
            entity_type="wallet",
            entity_id=str(wallet.id),
            detail=f"amount_kobo: {payload.amount}",
        )
        session.commit()
    except InsufficientBalance as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except Exception:
        session.rollback()
        raise

    return MoveOut(
        movement_id=str(movement),
        amount=payload.amount,
        wallet_balance=balance(session, wallet.account_id),
        salary_balance=balance(session, salary_account.id),
        replayed=False,
    )
