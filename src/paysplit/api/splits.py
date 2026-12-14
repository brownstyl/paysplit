"""Split execution and money-read endpoints.

`POST /splits/run-now` is the manual trigger. It is not a special code path:
it calls the same `execute_split` the automatic path uses, with a different
`trigger` value. Two paths that both move money is how one of them ends up
missing an eligibility check.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit.auth.deps import require_kyc_approved, require_verified_user
from paysplit.db.models import (
    Account,
    AccountKind,
    SalaryPayment,
    SplitAllocation,
    SplitExecution,
    Transfer,
    User,
)
from paysplit.db.session import get_session
from paysplit.ledger.ledger import InsufficientBalance, balance
from paysplit.providers.base import PaymentProvider
from paysplit.providers.hepaid import HePaidProvider
from paysplit.services.deposits import next_unsplit_payment
from paysplit.services.split_service import AlreadyExecuted, NotEligible, execute_split

router = APIRouter(tags=["splits"])


def get_payment_provider() -> PaymentProvider:
    return HePaidProvider()


class SalaryOut(BaseModel):
    account_number: str | None
    account_name: str | None
    bank_name: str | None
    balance: int
    currency: str


class RunNowOut(BaseModel):
    execution_id: str
    status: str
    salary_amount: int
    allocated_total: int
    remaining: int


class ExecutionOut(BaseModel):
    id: str
    trigger: str
    salary_amount: int
    allocated_total: int
    remaining: int
    status: str
    created_at: str


class AllocationOut(BaseModel):
    rule_name: str
    destination_type: str
    destination_id: str | None
    requested: int
    allocated: int
    status: str
    reason: str | None


class ExecutionDetailOut(ExecutionOut):
    # The breakdown the PRD asks for: every rule, what it asked for, what it
    # actually got, and why not when it was skipped.
    allocations: list[AllocationOut]
    pay_cycle: str


@router.get("/me/salary-account", response_model=SalaryOut)
def my_salary_account(
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> SalaryOut:
    account = session.scalars(
        select(Account).where(
            Account.user_id == user.id, Account.kind == AccountKind.SALARY
        )
    ).first()
    if account is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "No salary account yet. Complete identity verification to get one.",
        )
    return SalaryOut(
        account_number=account.account_number,
        account_name=account.account_name,
        bank_name=account.bank_name,
        balance=balance(session, account.id),
        currency=account.currency,
    )


@router.post("/splits/run-now", response_model=RunNowOut)
def run_now(
    session: Session = Depends(get_session),
    # KYC here, not merely email verification: this moves money.
    user: User = Depends(require_kyc_approved),
    provider: PaymentProvider = Depends(get_payment_provider),
) -> RunNowOut:
    # A payment with no execution at all. Oldest first, so a deposit left
    # unallocated by the one-automatic-split-per-cycle rule is the one picked
    # up next. The client never names the payment, so it cannot point this at
    # something already split.
    salary = next_unsplit_payment(session, user.id)

    if salary is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "No unsplit salary available. Salary must be confirmed and unallocated.",
        )

    try:
        execution = execute_split(
            session, salary=salary, provider=provider, trigger="manual"
        )
        session.commit()
    except AlreadyExecuted:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "This salary was already split")
    except InsufficientBalance:
        session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Salary funds are not available for splitting yet"
        )
    except NotEligible as exc:
        session.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc))

    return RunNowOut(
        execution_id=str(execution.id),
        status=execution.status.value,
        salary_amount=execution.salary_amount,
        allocated_total=execution.allocated_total,
        remaining=execution.remaining,
    )


@router.get("/splits", response_model=list[ExecutionOut])
def split_history(
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> list[ExecutionOut]:
    rows = session.scalars(
        select(SplitExecution)
        .where(SplitExecution.user_id == user.id)
        .order_by(SplitExecution.created_at.desc())
    )
    return [
        ExecutionOut(
            id=str(e.id),
            trigger=e.trigger,
            salary_amount=e.salary_amount,
            allocated_total=e.allocated_total,
            remaining=e.remaining,
            status=e.status.value,
            created_at=e.created_at.isoformat(),
        )
        for e in rows
    ]


@router.get("/splits/{execution_id}", response_model=ExecutionDetailOut)
def split_detail(
    execution_id: uuid.UUID,
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> ExecutionDetailOut:
    """One execution with its full per-rule breakdown.

    Scoped by user_id: an execution id belonging to somebody else is a 404, not
    their financial breakdown.
    """
    execution = session.get(SplitExecution, execution_id)
    if execution is None or execution.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Execution not found")

    rows = session.scalars(
        select(SplitAllocation)
        .where(SplitAllocation.execution_id == execution.id)
        .order_by(SplitAllocation.created_at)
    )

    return ExecutionDetailOut(
        id=str(execution.id),
        trigger=execution.trigger,
        salary_amount=execution.salary_amount,
        allocated_total=execution.allocated_total,
        remaining=execution.remaining,
        status=execution.status.value,
        created_at=execution.created_at.isoformat(),
        pay_cycle=execution.pay_cycle,
        allocations=[
            AllocationOut(
                rule_name=a.rule_name,
                destination_type=a.destination_type,
                destination_id=str(a.destination_id) if a.destination_id else None,
                requested=a.requested,
                allocated=a.allocated,
                status=a.status,
                reason=a.reason,
            )
            for a in rows
        ],
    )


@router.get("/transfers")
def transfer_history(
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
) -> list[dict]:
    rows = session.scalars(
        select(Transfer)
        .where(Transfer.user_id == user.id)
        .order_by(Transfer.created_at.desc())
    )
    return [
        {
            "id": str(t.id),
            "amount": t.amount,
            "currency": t.currency,
            "status": t.status.value,
            "provider_reference": t.provider_reference,
            "failure_reason": t.failure_reason,
            "created_at": t.created_at.isoformat(),
        }
        for t in rows
    ]
