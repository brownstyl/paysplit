"""Split execution tests.

These prove the claims that actually matter and cannot be proven by the pure
engine tests: that a transfer is booked once, that a retry cannot send twice,
and that a failed transfer returns the money rather than keeping it.

Need a real Postgres (row locks and unique constraints are the subject).
"""

from __future__ import annotations

import os
import uuid

import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from paysplit.db.models import (  # noqa: E402
    Account,
    AccountKind,
    AllocationMethod,
    Base,
    Beneficiary,
    LedgerEntry,
    RuleStatus,
    SalaryPayment,
    SplitRule,
    TransactionType,
    Transfer,
    TransferStatus,
    User,
    Wallet,
)
from paysplit.db.session import normalize_url  # noqa: E402
from paysplit.ledger.ledger import Posting, balance, post_movement  # noqa: E402
from paysplit.providers.base import (  # noqa: E402
    PaymentProvider,
    TransferResult,
    TransferState,
    VirtualAccount,
)
from paysplit.services.split_service import (  # noqa: E402
    AlreadyExecuted,
    execute_split,
    settle_transfer,
)

DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(
        not DATABASE_URL,
        reason="needs TEST_DATABASE_URL (real Postgres) - these test locks and constraints",
    ),
]


class FakeProvider(PaymentProvider):
    """Records calls so the tests can assert *how many* transfers were sent."""

    name = "fake"

    def __init__(self, state: TransferState = TransferState.SUCCESS) -> None:
        self.state = state
        self.transfers: list[dict] = []

    def create_virtual_account(self, **_):  # pragma: no cover - unused
        return VirtualAccount("0123456789", "Test", "Test Bank", "va_1")

    def pay_in(self, **_):  # pragma: no cover - unused
        return TransferResult("payin_1", TransferState.SUCCESS, {})

    def transfer(self, **kwargs):
        self.transfers.append(kwargs)
        return TransferResult(f"tr_{len(self.transfers)}", self.state, {})

    def verify_webhook(self, *, headers, body) -> bool:  # pragma: no cover
        return True

    def parse_webhook(self, *, body) -> dict:  # pragma: no cover
        return {}


@pytest.fixture()
def session():
    engine = create_engine(normalize_url(DATABASE_URL), future=True)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
        s.rollback()
    engine.dispose()


def _world(session: Session, salary_kobo: int = 60_000_000):
    """A user with a funded salary account, a wallet and a beneficiary."""
    user = User(
        email=f"u{uuid.uuid4()}@example.com",
        password_hash="x",
        first_name="A",
        last_name="B",
        email_verified=True,
    )
    session.add(user)
    session.flush()

    salary_acct = Account(user_id=user.id, kind=AccountKind.SALARY)
    clearing = Account(user_id=user.id, kind=AccountKind.PROVIDER_CLEARING)
    external = Account(kind=AccountKind.EXTERNAL)
    wallet_acct = Account(user_id=user.id, kind=AccountKind.WALLET)
    session.add_all([salary_acct, clearing, external, wallet_acct])
    session.flush()

    # Fund the salary account from the platform side, so the ledger balances.
    platform = Account(kind=AccountKind.PLATFORM)
    session.add(platform)
    session.flush()
    post_movement(
        session,
        transaction_type=TransactionType.SALARY_RECEIVED,
        reference="sal_seed",
        postings=[
            Posting(platform.id, -salary_kobo),
            Posting(salary_acct.id, salary_kobo),
        ],
    )

    wallet = Wallet(
        user_id=user.id, account_id=wallet_acct.id, name="Savings", category="savings"
    )
    benef = Beneficiary(
        user_id=user.id,
        name="Mother",
        category="family",
        bank_name="Test Bank",
        bank_code="000",
        account_number="0123456789",
    )
    session.add_all([wallet, benef])
    session.flush()

    salary = SalaryPayment(
        user_id=user.id,
        provider_reference="prov_salary_1",
        account_id=salary_acct.id,
        amount=salary_kobo,
        pay_cycle="2026-12",
        confirmed=True,
    )
    session.add(salary)
    session.flush()
    return user, salary, wallet, benef, salary_acct, wallet_acct, clearing, external


def test_wallet_and_beneficiary_split(session):
    user, salary, wallet, benef, salary_acct, wallet_acct, _, _ = _world(session)
    session.add_all([
        SplitRule(
            user_id=user.id, name="save", wallet_id=wallet.id,
            method=AllocationMethod.FIXED, value="10000000",
            priority=1, status=RuleStatus.ACTIVE,
        ),
        SplitRule(
            user_id=user.id, name="mother", beneficiary_id=benef.id,
            method=AllocationMethod.FIXED, value="5000000",
            priority=2, status=RuleStatus.ACTIVE,
        ),
    ])
    session.flush()

    provider = FakeProvider()
    execution = execute_split(session, salary=salary, provider=provider)
    session.flush()

    assert execution.allocated_total == 15_000_000
    assert execution.remaining == 45_000_000
    assert balance(session, wallet_acct.id) == 10_000_000
    assert len(provider.transfers) == 1


def test_transfer_idempotency_key_is_deterministic(session):
    user, salary, _, benef, *rest = _world(session)
    session.add(SplitRule(
        user_id=user.id, name="mother", beneficiary_id=benef.id,
        method=AllocationMethod.FIXED, value="5000000",
        priority=1, status=RuleStatus.ACTIVE,
    ))
    session.flush()

    provider = FakeProvider()
    execute_split(session, salary=salary, provider=provider)
    session.flush()

    assert len(provider.transfers) == 1
    key = provider.transfers[0]["idempotency_key"]
    # Derived, so it is reproducible from the instruction alone.
    assert key.startswith("prov_salary_1:")


def test_second_execution_for_same_salary_is_refused(session):
    user, salary, _, benef, *rest = _world(session)
    session.add(SplitRule(
        user_id=user.id, name="mother", beneficiary_id=benef.id,
        method=AllocationMethod.FIXED, value="5000000",
        priority=1, status=RuleStatus.ACTIVE,
    ))
    session.flush()

    provider = FakeProvider()
    execute_split(session, salary=salary, provider=provider)
    session.flush()

    with pytest.raises(AlreadyExecuted):
        execute_split(session, salary=salary, provider=provider)


def test_failed_transfer_returns_money_to_salary(session):
    user, salary, _, benef, salary_acct, _, clearing, _ = _world(session)
    session.add(SplitRule(
        user_id=user.id, name="mother", beneficiary_id=benef.id,
        method=AllocationMethod.FIXED, value="5000000",
        priority=1, status=RuleStatus.ACTIVE,
    ))
    session.flush()

    provider = FakeProvider(state=TransferState.PENDING)
    execute_split(session, salary=salary, provider=provider)
    session.flush()

    # Money left salary for clearing, but has not gone out yet.
    assert balance(session, salary_acct.id) == 55_000_000
    assert balance(session, clearing.id) == 5_000_000

    transfer = session.scalars(select(Transfer)).one()
    settle_transfer(session, transfer=transfer, state=TransferState.FAILED, reason="bank down")
    session.flush()

    # Back where it started: nothing lost.
    assert balance(session, salary_acct.id) == 60_000_000
    assert balance(session, clearing.id) == 0
    assert transfer.status is TransferStatus.FAILED


def test_successful_transfer_leaves_platform(session):
    user, salary, _, benef, salary_acct, _, clearing, external = _world(session)
    session.add(SplitRule(
        user_id=user.id, name="mother", beneficiary_id=benef.id,
        method=AllocationMethod.FIXED, value="5000000",
        priority=1, status=RuleStatus.ACTIVE,
    ))
    session.flush()

    provider = FakeProvider(state=TransferState.PENDING)
    execute_split(session, salary=salary, provider=provider)
    session.flush()

    transfer = session.scalars(select(Transfer)).one()
    settle_transfer(session, transfer=transfer, state=TransferState.SUCCESS)
    session.flush()

    assert balance(session, salary_acct.id) == 55_000_000
    assert balance(session, clearing.id) == 0
    assert balance(session, external.id) == 5_000_000


def test_insufficient_funds_skips_rule(session):
    user, salary, wallet, _, *_ = _world(session, salary_kobo=10_000_000)
    session.add(SplitRule(
        user_id=user.id, name="too_big", wallet_id=wallet.id,
        method=AllocationMethod.FIXED, value="20000000",
        priority=1, status=RuleStatus.ACTIVE,
    ))
    session.flush()

    provider = FakeProvider()
    execution = execute_split(session, salary=salary, provider=provider)
    session.flush()

    assert execution.allocated_total == 0
    assert execution.remaining == 10_000_000
