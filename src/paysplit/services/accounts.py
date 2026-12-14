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

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

log = logging.getLogger("paysplit.accounts")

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


def provision_salary_account(
    session: Session, user: User, *, provider=None
) -> Account:
    """Create the dedicated collection account, asking the provider if possible.

    FR-07 wants a real virtual account from a payment partner. That call is
    attempted only when a provider is supplied, and any failure falls back to a
    local account with no number.

    Why fall back rather than propagate: an unreachable provider must not block
    KYC approval, which is what triggers provisioning. A user with a local
    account can still be split correctly by the ledger; they just can't be paid
    a real salary yet, and `has_virtual_account` on the response says so. Failing
    the whole request would leave them unable to use the product at all.
    """
    existing = session.scalars(
        select(Account).where(
            Account.user_id == user.id, Account.kind == AccountKind.SALARY
        )
    ).first()
    if existing is not None:
        return existing

    account = Account(user_id=user.id, kind=AccountKind.SALARY, currency="NGN")

    if provider is not None:
        try:
            va = provider.create_virtual_account(
                user_ref=str(user.id),
                name=f"{user.first_name} {user.last_name}".strip(),
                email=user.email,
            )
            account.provider = provider.name
            account.provider_account_ref = va.provider_reference
            account.account_number = va.account_number
            account.account_name = va.account_name
            account.bank_name = va.bank_name
        except Exception:  # provider unreachable or unsupported
            log.warning(
                "virtual account provisioning failed for user %s; using a local account",
                user.id,
                exc_info=True,
            )

    session.add(account)
    session.flush()
    return account


def ensure_salary_account(session: Session, user: User) -> Account:
    """The user's dedicated collection account.

    Created locally if it does not exist. Use `provision_salary_account` when a
    payment provider is available and a real account number is wanted.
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
