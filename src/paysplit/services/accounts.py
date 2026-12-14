"""Account provisioning.

Every balance in this system sits on an `Account`. Two of them are created here
because several code paths need them and duplicating the logic is how you end up
with two salary accounts for one user.

- The salary account receives the user's pay.
- The platform account is the counterparty for money entering the system. An
  incoming salary is `platform -> salary`, which is what keeps that movement
  balanced without inventing money.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit.db.models import Account, AccountKind, User


def ensure_platform_account(session: Session) -> Account:
    """The single system-side counterparty. Created on first use."""
    account = session.scalars(
        select(Account).where(Account.kind == AccountKind.PLATFORM)
    ).first()
    if account is not None:
        return account

    account = Account(kind=AccountKind.PLATFORM, currency="NGN")
    session.add(account)
    session.flush()
    return account


def ensure_salary_account(session: Session, user: User) -> Account:
    """The user's dedicated collection account.

    In production this is created after the payment provider returns a virtual
    account. Until that adapter is wired, the account exists locally with no
    number, which is enough for the ledger and the split to work.
    """
    account = session.scalars(
        select(Account).where(
            Account.user_id == user.id, Account.kind == AccountKind.SALARY
        )
    ).first()
    if account is not None:
        return account

    account = Account(user_id=user.id, kind=AccountKind.SALARY, currency="NGN")
    session.add(account)
    session.flush()
    return account


def ensure_clearing_account(session: Session, user: User) -> Account:
    """Holds money that has left the salary account but not yet the platform."""
    account = session.scalars(
        select(Account).where(
            Account.user_id == user.id, Account.kind == AccountKind.PROVIDER_CLEARING
        )
    ).first()
    if account is not None:
        return account

    account = Account(user_id=user.id, kind=AccountKind.PROVIDER_CLEARING, currency="NGN")
    session.add(account)
    session.flush()
    return account


def ensure_external_account(session: Session) -> Account:
    """Counterparty for money that has left the platform entirely."""
    account = session.scalars(
        select(Account).where(Account.kind == AccountKind.EXTERNAL)
    ).first()
    if account is not None:
        return account

    account = Account(kind=AccountKind.EXTERNAL, currency="NGN")
    session.add(account)
    session.flush()
    return account


def new_reference(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"
