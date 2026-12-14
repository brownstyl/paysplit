"""Idempotency tests.

These encode the rules from the task, and they are written so they fail against
the old per-cycle constraint:

    one SalaryPayment + one SplitExecution for a repeated provider reference
    two deposits in one month  -> both recorded, exactly one automatic split
    Run Now on the leftover    -> one manual split; a second call is refused
    a deposit in a new month   -> gets its own automatic split

Need a real Postgres: the behaviour under test is a partial unique index.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, func, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from paysplit.db.models import (  # noqa: E402
    AllocationMethod,
    Base,
    RuleStatus,
    SalaryPayment,
    SplitExecution,
    SplitRule,
    User,
    Wallet,
    Account,
    AccountKind,
)
from paysplit.db.session import normalize_url  # noqa: E402
from paysplit.services.accounts import ensure_clearing_account, ensure_salary_account  # noqa: E402
from paysplit.services.deposits import next_unsplit_payment, record_deposit  # noqa: E402
from paysplit.services.split_service import AlreadyExecuted, execute_split  # noqa: E402
from tests.test_split_service import FakeProvider  # noqa: E402

DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(
        not DATABASE_URL,
        reason="needs TEST_DATABASE_URL (real Postgres) - tests a partial unique index",
    ),
]


@pytest.fixture()
def session():
    engine = create_engine(normalize_url(DATABASE_URL), future=True)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
        s.rollback()
    engine.dispose()


def _user_with_wallet(session: Session) -> tuple[User, Wallet]:
    user = User(
        email=f"idem{uuid.uuid4().hex[:8]}@example.com",
        password_hash="x",
        first_name="A",
        last_name="B",
        email_verified=True,
    )
    session.add(user)
    session.flush()

    account = Account(user_id=user.id, kind=AccountKind.WALLET)
    session.add(account)
    session.flush()

    wallet = Wallet(
        user_id=user.id, account_id=account.id, name="Savings", category="savings"
    )
    session.add(wallet)
    session.flush()

    ensure_salary_account(session, user)
    # The app creates this at registration (api/auth.py). A user without it
    # cannot pay anyone, because every outbound transfer is booked through it.
    ensure_clearing_account(session, user)
    session.flush()

    session.add(
        SplitRule(
            user_id=user.id,
            name="save",
            wallet_id=wallet.id,
            method=AllocationMethod.FIXED,
            value="10000000",
            priority=1,
            status=RuleStatus.ACTIVE,
        )
    )
    session.flush()
    return user, wallet


def test_duplicate_reference_creates_one_payment_and_one_execution(session):
    user, _ = _user_with_wallet(session)
    provider = FakeProvider()

    first = record_deposit(
        session,
        user=user,
        provider_reference="dep_1",
        amount=60_000_000,
        pay_cycle="2026-12",
        provider=provider,
    )
    assert first.duplicate is False
    assert first.execution is not None
    session.commit()

    second = record_deposit(
        session,
        user=user,
        provider_reference="dep_1",
        amount=60_000_000,
        pay_cycle="2026-12",
        provider=provider,
    )
    session.commit()

    assert second.duplicate is True
    assert session.scalar(select(func.count()).select_from(SalaryPayment)) == 1
    assert session.scalar(select(func.count()).select_from(SplitExecution)) == 1


def test_two_deposits_same_month_one_automatic_split(session):
    user, _ = _user_with_wallet(session)
    provider = FakeProvider()

    first = record_deposit(
        session,
        user=user,
        provider_reference="dep_a",
        amount=60_000_000,
        pay_cycle="2026-12",
        provider=provider,
    )
    assert first.execution is not None
    session.commit()

    second = record_deposit(
        session,
        user=user,
        provider_reference="dep_b",
        amount=40_000_000,
        pay_cycle="2026-12",
        provider=provider,
    )
    session.commit()

    # Both deposits survive: this is the whole point of the change.
    assert session.scalar(select(func.count()).select_from(SalaryPayment)) == 2
    assert second.duplicate is False
    assert second.execution is None
    assert second.unallocated_reason == "cycle_already_split"

    autos = session.scalars(
        select(SplitExecution).where(SplitExecution.trigger == "automatic")
    ).all()
    assert len(autos) == 1


def test_second_deposit_can_be_run_manually_once(session):
    user, _ = _user_with_wallet(session)
    provider = FakeProvider()

    record_deposit(
        session, user=user, provider_reference="dep_a", amount=60_000_000,
        pay_cycle="2026-12", provider=provider,
    )
    session.commit()
    record_deposit(
        session, user=user, provider_reference="dep_b", amount=40_000_000,
        pay_cycle="2026-12", provider=provider,
    )
    session.commit()

    pending = next_unsplit_payment(session, user.id)
    assert pending is not None
    assert pending.provider_reference == "dep_b"

    manual = execute_split(session, salary=pending, provider=provider, trigger="manual")
    session.commit()
    assert manual.trigger == "manual"
    assert manual.pay_cycle == "2026-12"

    # The partial index only covers automatic runs, so the manual one was
    # allowed; the salary_payment_id uniqueness is what stops a second.
    with pytest.raises(AlreadyExecuted):
        execute_split(session, salary=pending, provider=provider, trigger="manual")
    assert next_unsplit_payment(session, user.id) is None


def test_deposit_in_new_month_gets_its_own_automatic_split(session):
    user, _ = _user_with_wallet(session)
    provider = FakeProvider()

    november = record_deposit(
        session, user=user, provider_reference="dep_nov", amount=10_000_000,
        pay_cycle="2026-11", provider=provider,
    )
    december = record_deposit(
        session, user=user, provider_reference="dep_dec", amount=10_000_000,
        pay_cycle="2026-12", provider=provider,
    )
    session.commit()

    assert november.execution is not None
    assert december.execution is not None
    assert session.scalar(select(func.count()).select_from(SplitExecution)) == 2
