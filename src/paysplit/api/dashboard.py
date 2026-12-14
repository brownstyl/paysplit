"""Dashboard summary (FR-21).

One call that answers "where do I stand?" rather than making the client fan out
to six endpoints. Everything here is derived from the ledger, so the numbers
cannot disagree with the transaction history.

What the PRD explicitly demands and this respects:

- salary received, allocated, and remaining are shown **separately** - internal
  wallet allocations are not new income and must not be added to it
- the expected date is labelled as expected, never as confirmed
- pending and failed transfers are not counted as successful balance
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from paysplit.auth.deps import require_verified_user
from paysplit.db.models import (
    Account,
    AccountKind,
    LedgerEntry,
    SplitExecution,
    TransactionType,
    Transfer,
    TransferStatus,
    User,
    Wallet,
)
from paysplit.db.session import get_session
from paysplit.ledger.ledger import balance

router = APIRouter(tags=["dashboard"])


class WalletSummary(BaseModel):
    id: str
    name: str
    category: str
    balance: int
    target_amount: int | None


class DashboardOut(BaseModel):
    salary_account: dict | None
    salary_received_total: int
    allocated_total: int
    wallet_balance_total: int
    salary_remaining: int
    wallets: list[WalletSummary]
    pending_transfers: int
    failed_transfers: int
    last_split_status: str | None
    next_expected_salary_date: str | None
    kyc_status: str
    email_verified: bool


def _salary_sum_received(session: Session, account_ids: list) -> int:
    """Money that genuinely arrived from outside.

    Only SALARY_RECEIVED counts. Wallet allocations are internal and adding them
    would double-count the same kobo as both income and allocation.
    """
    total = session.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount), 0)).where(
            LedgerEntry.account_id.in_(account_ids),
            LedgerEntry.transaction_type == TransactionType.SALARY_RECEIVED,
            LedgerEntry.amount > 0,
        )
    )
    return int(total or 0)


def _allocated_total(session: Session, user_id) -> int:
    total = session.scalar(
        select(func.coalesce(func.sum(SplitExecution.allocated_total), 0)).where(
            SplitExecution.user_id == user_id
        )
    )
    return int(total or 0)


def _next_expected_date(day: int | None) -> str | None:
    """The next occurrence of the expected salary day.

    Clamped to the month's last day, so "31" in February becomes the 28th (or
    29th) rather than overflowing into March. It is a label only - nothing
    schedules anything from this value.
    """
    if day is None:
        return None

    today = datetime.now(timezone.utc).date()
    last_this_month = calendar.monthrange(today.year, today.month)[1]
    candidate = date(today.year, today.month, min(day, last_this_month))

    if candidate < today:
        year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        candidate = date(year, month, min(day, calendar.monthrange(year, month)[1]))

    return candidate.isoformat()


@router.get("/dashboard", response_model=DashboardOut)
def dashboard(
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> DashboardOut:
    accounts = list(
        session.scalars(select(Account).where(Account.user_id == user.id))
    )
    account_ids = [a.id for a in accounts]

    salary_account = next(
        (a for a in accounts if a.kind is AccountKind.SALARY), None
    )

    wallets = list(
        session.scalars(
            select(Wallet).where(Wallet.user_id == user.id).order_by(Wallet.created_at)
        )
    )
    wallet_summaries = [
        WalletSummary(
            id=str(w.id),
            name=w.name,
            category=w.category,
            balance=balance(session, w.account_id),
            target_amount=w.target_amount,
        )
        for w in wallets
    ]

    transfer_counts = dict(
        session.execute(
            select(Transfer.status, func.count())
            .where(Transfer.user_id == user.id)
            .group_by(Transfer.status)
        ).all()
    )

    last_execution = session.scalars(
        select(SplitExecution)
        .where(SplitExecution.user_id == user.id)
        .order_by(SplitExecution.created_at.desc())
    ).first()

    return DashboardOut(
        salary_account=(
            {
                "account_number": salary_account.account_number,
                "account_name": salary_account.account_name,
                "bank_name": salary_account.bank_name,
                "balance": balance(session, salary_account.id),
                "currency": salary_account.currency,
            }
            if salary_account
            else None
        ),
        salary_received_total=_salary_sum_received(session, account_ids),
        allocated_total=_allocated_total(session, user.id),
        wallet_balance_total=sum(w.balance for w in wallet_summaries),
        salary_remaining=(
            balance(session, salary_account.id) if salary_account else 0
        ),
        wallets=wallet_summaries,
        pending_transfers=int(transfer_counts.get(TransferStatus.PENDING, 0)),
        failed_transfers=int(transfer_counts.get(TransferStatus.FAILED, 0)),
        last_split_status=last_execution.status.value if last_execution else None,
        next_expected_salary_date=_next_expected_date(user.expected_salary_day),
        kyc_status=user.kyc_status.value,
        email_verified=user.email_verified,
    )


class SalaryDateIn(BaseModel):
    day: int = Field(ge=1, le=31, description="Day of the month salary normally arrives")


class SalaryDateOut(BaseModel):
    expected_salary_day: int
    next_expected_salary_date: str
    note: str = (
        "This is an estimate. It never triggers a split; only a confirmed "
        "salary payment does."
    )


@router.put("/me/expected-salary-date", response_model=SalaryDateOut)
def set_expected_salary_date(
    payload: SalaryDateIn,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> SalaryDateOut:
    """Set or change the expected salary day (FR-08).

    Stored as a day number 1-31, not a date, because the user's payday repeats
    monthly. Nothing schedules from it - FR-08 is explicit that reaching this
    date must not execute a split.
    """
    user.expected_salary_day = payload.day
    session.commit()

    next_date = _next_expected_date(payload.day)
    if next_date is None:  # pragma: no cover - day is required by validation
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Invalid day")

    return SalaryDateOut(
        expected_salary_day=payload.day,
        next_expected_salary_date=next_date,
    )
