"""Recording an incoming salary deposit.

Both the sandbox pay-in and the provider webhook need the same three steps, and
they must agree on all of them, so they live here rather than being copied:

1. Record the deposit. A repeat of the same provider reference returns the
   existing row with no side effects. Any other conflict still raises.
2. Post the ledger movement, once.
3. If this user has no automatic split for the cycle, run one. If they already
   do, the deposit stays recorded and unallocated.

The distinction that matters: deposits are deduplicated **per payment**
(provider_reference), while automatic splits are limited to **one per user per
cycle**. A second real deposit in the same month is therefore never lost - it
just isn't auto-split.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from paysplit.db.models import (
    SalaryPayment,
    SplitExecution,
    TransactionType,
    User,
)
from paysplit.ledger.ledger import Posting, post_movement
from paysplit.providers.base import PaymentProvider
from paysplit.services.accounts import ensure_platform_account, ensure_salary_account
from paysplit.services.split_service import (
    AlreadySplitThisCycle,
    InsufficientBalance,
    NotEligible,
    execute_split,
    _pg_constraint,
)

log = logging.getLogger("paysplit.deposits")


@dataclass(frozen=True)
class IntakeResult:
    salary: SalaryPayment
    duplicate: bool
    execution: SplitExecution | None
    unallocated_reason: str | None = None


def record_deposit(
    session: Session,
    *,
    user: User,
    provider_reference: str,
    amount: int,
    pay_cycle: str,
    provider: PaymentProvider,
    run_split: bool = True,
    description: str = "Salary pay-in",
) -> IntakeResult:
    """Record a confirmed deposit and, if eligible, split it.

    Caller owns the commit. On a duplicate this returns without side effects, so
    it is safe to call from a webhook that may be retried.
    """
    if amount <= 0:
        raise ValueError("deposit amount must be positive")
    if not pay_cycle or len(pay_cycle) != 7:
        raise ValueError("pay_cycle must be YYYY-MM")

    # Idempotency check first. Cheaper than provoking a constraint violation,
    # and it lets a replayed webhook return the same answer as the first call.
    existing = session.scalars(
        select(SalaryPayment).where(
            SalaryPayment.provider_reference == provider_reference
        )
    ).first()
    if existing is not None:
        return IntakeResult(salary=existing, duplicate=True, execution=None)

    salary_account = ensure_salary_account(session, user)
    platform = ensure_platform_account(session)

    salary = SalaryPayment(
        user_id=user.id,
        account_id=salary_account.id,
        provider_reference=provider_reference,
        amount=amount,
        currency="NGN",
        pay_cycle=pay_cycle,
        confirmed=True,
    )
    session.add(salary)

    # Incoming money: platform -> salary. Balanced.
    post_movement(
        session,
        transaction_type=TransactionType.SALARY_RECEIVED,
        reference=provider_reference,
        description=description,
        postings=[
            Posting(account_id=platform.id, amount=-amount),
            Posting(account_id=salary_account.id, amount=amount),
        ],
    )

    try:
        session.flush()
    except IntegrityError as exc:
        # Only the provider reference is a legitimate duplicate. Anything else
        # is a real failure and must not be silently treated as "already done".
        if _pg_constraint(exc) in (None, "salary_payments_provider_reference_key"):
            session.rollback()
            existing = session.scalars(
                select(SalaryPayment).where(
                    SalaryPayment.provider_reference == provider_reference
                )
            ).one()
            return IntakeResult(salary=existing, duplicate=True, execution=None)
        raise

    if not run_split:
        return IntakeResult(
            salary=salary, duplicate=False, execution=None, unallocated_reason="split_disabled"
        )

    # One automatic split per user per cycle. Checked here for a clean answer,
    # enforced by the partial unique index for the concurrent case.
    already = session.scalars(
        select(SplitExecution).where(
            SplitExecution.user_id == user.id,
            SplitExecution.pay_cycle == pay_cycle,
            SplitExecution.trigger == "automatic",
        )
    ).first()
    if already is not None:
        return IntakeResult(
            salary=salary,
            duplicate=False,
            execution=None,
            unallocated_reason="cycle_already_split",
        )

    try:
        execution = execute_split(
            session, salary=salary, provider=provider, trigger="automatic"
        )
    except AlreadySplitThisCycle:
        # Lost the race to another worker. Deposit stands, unallocated.
        return IntakeResult(
            salary=salary,
            duplicate=False,
            execution=None,
            unallocated_reason="cycle_already_split",
        )
    except (InsufficientBalance, NotEligible) as exc:
        _notify_salary_received(session, user=user, salary=salary)
        return IntakeResult(
            salary=salary,
            duplicate=False,
            execution=None,
            unallocated_reason=f"not_executed: {exc}",
        )

    # The salary landed; tell them. Sent after the split so the user gets one
    # notification describing the whole cycle rather than two in a row.
    _notify_salary_received(session, user=user, salary=salary)
    return IntakeResult(salary=salary, duplicate=False, execution=execution)


def _notify_salary_received(session: Session, *, user: User, salary: SalaryPayment) -> None:
    """Best-effort. The deposit is already recorded, so mail cannot undo it."""
    try:
        from paysplit.services import notifications

        notifications.salary_received(user=user, salary=salary)
    except Exception:  # pragma: no cover
        log.exception("salary notification failed for %s", salary.id)


def next_unsplit_payment(session: Session, user_id) -> SalaryPayment | None:
    """Oldest confirmed deposit with no execution. Used by manual Run Now."""
    return session.scalars(
        select(SalaryPayment)
        .join(
            SplitExecution,
            SplitExecution.salary_payment_id == SalaryPayment.id,
            isouter=True,
        )
        .where(
            SalaryPayment.user_id == user_id,
            SalaryPayment.confirmed.is_(True),
            SplitExecution.id.is_(None),
        )
        .order_by(SalaryPayment.created_at)
    ).first()
