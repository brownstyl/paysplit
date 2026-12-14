"""The double-entry ledger.

Nothing here stores a balance. A balance is SUM(amount) over an account's
entries. That means an account's balance cannot disagree with its history,
because it *is* its history.

Sign convention: `amount` is signed in kobo.
  positive  -> value enters the account
  negative  -> value leaves the account

So every *movement* is a set of entries sharing a movement_id that sum to zero.
That single invariant is what "debits equal credits" means here, and
`post_movement` refuses to write anything that breaks it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from paysplit.db.models import Account, LedgerEntry, TransactionType


class LedgerError(Exception):
    pass


class UnbalancedEntry(LedgerError):
    pass


class InsufficientBalance(LedgerError):
    pass


@dataclass(frozen=True)
class Posting:
    account_id: uuid.UUID
    amount: int  # signed kobo
    currency: str = "NGN"


def balance(session: Session, account_id: uuid.UUID) -> int:
    """Current balance, derived. Never read a stored column, because none exists."""
    total = session.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount), 0)).where(
            LedgerEntry.account_id == account_id
        )
    )
    return int(total or 0)


def balance_for_update(session: Session, account_id: uuid.UUID) -> int:
    """Balance with the account row locked until the transaction ends.

    Taking the lock on the account row before reading the balance is what stops
    two concurrent requests from both seeing enough funds and both spending
    them. The ledger rows themselves are append-only and never updated, so the
    lock has to live on the account.
    """
    session.execute(
        select(Account.id).where(Account.id == account_id).with_for_update()
    ).scalar_one()
    return balance(session, account_id)


def post_movement(
    session: Session,
    *,
    transaction_type: TransactionType,
    postings: list[Posting],
    reference: str | None = None,
    description: str | None = None,
    movement_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Write a balanced set of entries as one movement.

    Raises if the postings do not sum to zero, so an unbalanced movement can
    never reach the database. Returns the movement id so callers can link the
    affected transactions to it.

    Caller is responsible for having locked the accounts it is debiting.
    """
    if not postings:
        raise UnbalancedEntry("a movement needs at least two postings")

    totals: dict[str, int] = {}
    for posting in postings:
        totals[posting.currency] = totals.get(posting.currency, 0) + posting.amount

    for currency, total in totals.items():
        if total != 0:
            raise UnbalancedEntry(
                f"postings do not balance in {currency}: sum is {total}"
            )

    movement = movement_id or uuid.uuid4()

    session.add_all(
        [
            LedgerEntry(
                account_id=p.account_id,
                amount=p.amount,
                currency=p.currency,
                movement_id=movement,
                transaction_type=transaction_type,
                reference=reference,
                description=description,
            )
            for p in postings
        ]
    )
    session.flush()
    return movement


def require_balance(
    session: Session, account_id: uuid.UUID, amount: int, *, lock: bool = True
) -> int:
    """Assert an account can cover `amount`, returning the locked balance."""
    if amount <= 0:
        raise LedgerError("amount must be positive")
    current = balance_for_update(session, account_id) if lock else balance(session, account_id)
    if current < amount:
        raise InsufficientBalance(
            f"account {account_id} has {current}, needs {amount}"
        )
    return current
