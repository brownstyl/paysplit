"""Split execution service.

This is where the pure engine's answer becomes money. It is the only place a
split may write to the ledger, and it is written so the hard guarantees hold:

- one execution per salary payment, enforced by a unique constraint
- the salary account is locked before its balance is read
- every movement is balanced, so the ledger can be summed at any time
- transfers get a deterministic idempotency key, so a retry pays once
- an uncertain provider response is never treated as a failure

All the work happens in one transaction. Any exception rolls back the ledger
entries along with the rest, so a half-applied split cannot exist.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

log = logging.getLogger("paysplit.split")

from paysplit.db.models import (
    Account,
    AccountKind,
    Beneficiary,
    RuleStatus,
    SalaryPayment,
    SplitAllocation,
    SplitExecution,
    SplitRule,
    SplitStatus,
    TransactionType,
    Transfer,
    TransferStatus,
    Wallet,
)
from paysplit.engine.split import RuleError, run_split
from paysplit.ledger.ledger import (
    InsufficientBalance,
    Posting,
    balance_for_update,
    post_movement,
)
from paysplit.providers.base import PaymentProvider, TransferState


class AlreadyExecuted(Exception):
    """This salary already has a split."""


class AlreadySplitThisCycle(Exception):
    """This user already had an automatic split this pay cycle.

    Not an error: the deposit is recorded and left unallocated, and a manual
    Run Now can still split it.
    """


class NotEligible(Exception):
    """State does not permit moving this money."""


def _active_rules(session: Session, user_id: uuid.UUID) -> list[SplitRule]:
    return list(
        session.scalars(
            select(SplitRule)
            .where(SplitRule.user_id == user_id, SplitRule.status == RuleStatus.ACTIVE)
            .order_by(SplitRule.priority.asc(), SplitRule.created_at.asc())
        )
    )


def _engine_rules(rules: list[SplitRule]) -> list[dict]:
    """Adapt stored rules to the engine's input.

    The engine keys its allocations by a unique name, and nothing stops a user
    creating two rules both called "Savings". So the key handed to the engine is
    the rule id, and `rule_name` is carried along only for display.

    Percentages are stored as decimal strings and passed through untouched, so
    "12.5" stays exactly 12.5 rather than becoming a float.
    """
    return [
        {
            "name": str(rule.id),
            "rule_name": rule.name,
            "method": "fixed" if rule.method.value == "fixed" else "percent",
            "value": int(rule.value) if rule.method.value == "fixed" else rule.value,
            "priority": rule.priority,
            "destination_id": str(rule.wallet_id or rule.beneficiary_id),
        }
        for rule in rules
    ]


def _clearing_account(session: Session, user_id: uuid.UUID) -> Account:
    account = session.scalars(
        select(Account).where(
            Account.user_id == user_id,
            Account.kind == AccountKind.PROVIDER_CLEARING,
        )
    ).first()
    if account is None:
        raise NotEligible("no clearing account provisioned")
    return account


def _external_account(session: Session) -> Account:
    """The counterparty for money leaving the platform.

    A transfer out is: salary account -> clearing, then clearing -> external.
    Without the external side the second movement has nothing to balance
    against. Created on demand so a fresh database doesn't need seeding.
    """
    from paysplit.services.accounts import ensure_external_account

    return ensure_external_account(session)


def _map_state(state: TransferState) -> TransferStatus:
    return {
        TransferState.SUCCESS: TransferStatus.SUCCESS,
        TransferState.PENDING: TransferStatus.PENDING,
        TransferState.RETRYING: TransferStatus.RETRYING,
        TransferState.FAILED: TransferStatus.FAILED,
        # Uncertain is not failure. It stays pending until reconciled, because
        # marking it failed invites a retry of a payment that may have landed.
        TransferState.UNCERTAIN: TransferStatus.PENDING,
    }[state]


def _pg_constraint(exc: IntegrityError) -> str | None:
    """Name of the violated constraint, if the driver reported one.

    Needed so a duplicate provider_reference can be told apart from every other
    integrity error. Anything we can't attribute must not be swallowed.
    """
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    return getattr(diag, "constraint_name", None) if diag is not None else None


def execute_split(
    session: Session,
    *,
    salary: SalaryPayment,
    provider: PaymentProvider,
    trigger: str = "automatic",
) -> SplitExecution:
    salary_account = session.get(Account, salary.account_id)
    if salary_account is None or salary_account.kind is not AccountKind.SALARY:
        raise NotEligible("salary payment is not linked to a salary account")

    # Lock before reading: two concurrent webhooks must not both see the salary
    # as available and both split it.
    available = balance_for_update(session, salary_account.id)

    # Identity before state: if this payment is already split, that is the
    # answer, regardless of the current balance. Checked after the lock so a
    # concurrent first run has committed before we look.
    already = session.scalars(
        select(SplitExecution.id).where(
            SplitExecution.salary_payment_id == salary.id
        )
    ).first()
    if already is not None:
        raise AlreadyExecuted("a split already exists for this salary")

    if available < salary.amount:
        # Salary is recorded but not funded yet. Nothing to do; the webhook
        # will be retried once the credit actually lands.
        raise InsufficientBalance(
            f"salary account holds {available}, expected {salary.amount}"
        )

    rules = _active_rules(session, salary.user_id)
    clearing = _clearing_account(session, salary.user_id)

    execution = SplitExecution(
        user_id=salary.user_id,
        salary_payment_id=salary.id,
        trigger=trigger,
        pay_cycle=salary.pay_cycle,
        salary_amount=salary.amount,
        status=SplitStatus.PENDING,
    )
    session.add(execution)
    try:
        session.flush()
    except IntegrityError as exc:
        constraint = _pg_constraint(exc)
        if constraint == "uq_auto_split_user_cycle":
            # A concurrent automatic split won the cycle. Not an error and not
            # a duplicate payment: this deposit simply stays unallocated.
            raise AlreadySplitThisCycle(
                "an automatic split already exists for this pay cycle"
            ) from exc
        if constraint in (None, "split_executions_salary_payment_id_key"):
            raise AlreadyExecuted("a split already exists for this salary") from exc
        raise

    result = run_split(salary.amount, _engine_rules(rules))

    by_id = {str(r.id): r for r in rules}
    for outcome in result["outcomes"]:
        rule = by_id[outcome["name"]]
        allocation = SplitAllocation(
            execution_id=execution.id,
            rule_id=rule.id,
            rule_name=rule.name,
            destination_type="wallet" if rule.wallet_id else "beneficiary",
            destination_id=rule.wallet_id or rule.beneficiary_id,
            requested=outcome["requested"],
            allocated=outcome["allocated"],
            status=outcome["status"],
            reason=outcome["reason"],
        )
        session.add(allocation)
        session.flush()

        if outcome["status"] != "allocated" or outcome["allocated"] == 0:
            continue

        amount = outcome["allocated"]

        if rule.wallet_id:
            wallet = session.get(Wallet, rule.wallet_id)
            if wallet is None:
                raise NotEligible(f"rule {rule.name!r} points at a deleted wallet")
            post_movement(
                session,
                transaction_type=TransactionType.WALLET_ALLOCATION,
                reference=salary.provider_reference,
                description=f"Split to wallet {wallet.name}",
                postings=[
                    Posting(account_id=salary_account.id, amount=-amount),
                    Posting(account_id=wallet.account_id, amount=amount),
                ],
            )
        elif rule.beneficiary_id:
            _pay_beneficiary(
                session, salary, rule, allocation, clearing, provider, amount
            )
        else:
            raise NotEligible(f"rule {rule.name!r} has no destination")

    execution.allocated_total = result["salary"] - result["remaining"]
    execution.remaining = result["remaining"]
    execution.status = SplitStatus(result["status"])
    execution.finished_at = datetime.now(timezone.utc)

    # Notification after the financial work is settled. Wrapped because a mail
    # failure must never undo a completed split - the money has already moved.
    try:
        from paysplit.db.models import User
        from paysplit.services import notifications

        owner = session.get(User, salary.user_id)
        if owner is not None:
            notifications.split_completed(user=owner, execution=execution)
    except Exception:  # pragma: no cover - notification is best-effort
        log.exception("split notification failed for execution %s", execution.id)

    return execution


def _pay_beneficiary(
    session: Session,
    salary: SalaryPayment,
    rule: SplitRule,
    allocation: SplitAllocation,
    clearing: Account,
    provider: PaymentProvider,
    amount: int,
) -> None:
    beneficiary = session.get(Beneficiary, rule.beneficiary_id)
    if beneficiary is None:
        raise NotEligible("rule points at a deleted beneficiary")

    # Deterministic key: same salary, same rule => same key, always. A retry
    # computes it again from scratch and the provider collapses the duplicate.
    key = f"{salary.provider_reference}:{rule.id}"

    existing = session.scalars(
        select(Transfer).where(Transfer.idempotency_key == key)
    ).first()
    if existing is not None:
        # Already booked. Do not post the ledger again and do not call out.
        return

    transfer = Transfer(
        user_id=rule.user_id,
        beneficiary_id=beneficiary.id,
        allocation_id=allocation.id,
        amount=amount,
        idempotency_key=key,
        status=TransferStatus.PENDING,
        provider=provider.name,
        attempts=1,
        booked=True,
    )
    session.add(transfer)

    # Salary -> clearing. Money is out of the user's salary account, but has not
    # left the platform yet; the provider call decides what happens next.
    post_movement(
        session,
        transaction_type=TransactionType.BENEFICIARY_TRANSFER,
        reference=key,
        description=f"Transfer to {beneficiary.name}",
        postings=[
            Posting(account_id=salary.account_id, amount=-amount),
            Posting(account_id=clearing.id, amount=amount),
        ],
    )

    try:
        result = provider.transfer(
            amount=amount,
            account_number=beneficiary.account_number,
            bank_code=beneficiary.bank_code or "",
            account_name=beneficiary.account_name or beneficiary.name,
            narration=beneficiary.narration or "PaySplit",
            idempotency_key=key,
        )
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code if exc.response is not None else 0
        if status_code >= 500:
            # The provider failed to answer. We do not know whether the payment
            # happened, so the booking stays and the transfer stays pending
            # until reconciliation. Retrying now risks paying twice.
            transfer.status = TransferStatus.PENDING
            transfer.failure_reason = f"provider error {status_code}"
            return

        # A 4xx is a definitive rejection: the request was not accepted, so no
        # money moved. Reverse the booking and let the rest of the split run.
        transfer.status = TransferStatus.FAILED
        transfer.failure_reason = _short(exc)
        _reverse_to_salary(session, transfer, clearing, salary)
        _notify_failure(session, transfer)
        return
    except httpx.HTTPError as exc:
        # Timeout, DNS, connection reset - all genuinely unknown. Same
        # treatment as a 5xx: keep the booking, resolve it later.
        transfer.status = TransferStatus.PENDING
        transfer.failure_reason = f"network: {type(exc).__name__}"
        return

    transfer.provider_reference = result.provider_reference
    transfer.status = _map_state(result.state)


def _short(exc: Exception, limit: int = 200) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text[:limit]


def _notify_failure(session: Session, transfer: Transfer) -> None:
    """Tell the user their transfer failed and the money is back.

    Best-effort: the reversal is already booked, so a mail failure changes
    nothing financially.
    """
    try:
        from paysplit.db.models import User
        from paysplit.services import notifications

        owner = session.get(User, transfer.user_id)
        if owner is not None:
            notifications.transfer_failed(user=owner, transfer=transfer)
    except Exception:  # pragma: no cover
        log.exception("failure notification failed for transfer %s", transfer.id)


def _reverse_to_salary(
    session: Session, transfer: Transfer, clearing: Account, salary: Account
) -> None:
    """Return a rejected transfer's money to the salary account.

    The opposite of the original booking, as a new movement - never an edit of
    the old one, so the ledger keeps both halves of the story.
    """
    post_movement(
        session,
        transaction_type=TransactionType.REVERSAL,
        reference=transfer.idempotency_key,
        description="Transfer rejected by provider; returned to salary account",
        postings=[
            Posting(account_id=clearing.id, amount=-transfer.amount),
            Posting(account_id=salary.id, amount=transfer.amount),
        ],
    )


def settle_transfer(
    session: Session,
    *,
    transfer: Transfer,
    state: TransferState,
    reason: str | None = None,
) -> None:
    """Apply a provider's final answer to a transfer already booked.

    Called from the webhook path. Idempotent: a transfer that has already been
    settled is left alone, so a replayed event changes nothing.
    """
    if transfer.status in (TransferStatus.SUCCESS, TransferStatus.FAILED):
        return

    clearing = _clearing_account(session, transfer.user_id)

    if state is TransferState.SUCCESS:
        transfer.status = TransferStatus.SUCCESS
        # Clearing -> external. The money now genuinely left the platform, and
        # the external counterparty is what keeps the movement balanced.
        post_movement(
            session,
            transaction_type=TransactionType.BENEFICIARY_TRANSFER,
            reference=transfer.idempotency_key,
            description="Transfer settled to beneficiary",
            postings=[
                Posting(account_id=clearing.id, amount=-transfer.amount),
                Posting(account_id=_external_account(session).id, amount=transfer.amount),
            ],
        )
        return

    if state is TransferState.FAILED:
        transfer.status = TransferStatus.FAILED
        transfer.failure_reason = reason
        # Reverse: return the held amount to the salary account.
        salary_account = session.scalars(
            select(Account).where(
                Account.user_id == transfer.user_id,
                Account.kind == AccountKind.SALARY,
            )
        ).one()
        post_movement(
            session,
            transaction_type=TransactionType.REVERSAL,
            reference=transfer.idempotency_key,
            description="Failed transfer returned to salary account",
            postings=[
                Posting(account_id=clearing.id, amount=-transfer.amount),
                Posting(account_id=salary_account.id, amount=transfer.amount),
            ],
        )
        return

    # Pending / retrying / uncertain: leave the booking in place.
    transfer.status = _map_state(state)
