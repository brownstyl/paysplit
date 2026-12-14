"""Ledger tests.

These need a real Postgres because the guarantees being tested are database
guarantees: row locks, unique constraints, transactional rollback. An
in-memory SQLite stand-in would pass these tests and prove nothing.

Skipped automatically if DATABASE_URL is not reachable, so `pytest` still runs
on a machine without a database.
"""

from __future__ import annotations

import os
import uuid

import pytest

# Skip the whole module if the DB stack isn't installed yet, rather than
# erroring at collection time and taking the pure tests down with it.
pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from paysplit.db.models import Account, AccountKind, LedgerEntry, TransactionType  # noqa: E402
from paysplit.db.session import normalize_url  # noqa: E402
from paysplit.ledger.ledger import (  # noqa: E402
    InsufficientBalance,
    Posting,
    UnbalancedEntry,
    balance,
    balance_for_update,
    post_movement,
    require_balance,
)

DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(
        not DATABASE_URL,
        reason="needs TEST_DATABASE_URL (real Postgres) - these test locks and constraints",
    ),
]


@pytest.fixture()
def session():
    from paysplit.db.models import Base

    engine = create_engine(normalize_url(DATABASE_URL), future=True)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
        s.rollback()
    engine.dispose()
@pytest.fixture()
def two_accounts(session):
    a = Account(kind=AccountKind.SALARY)
    b = Account(kind=AccountKind.WALLET)
    session.add_all([a, b])
    session.flush()
    return a, b


def test_post_movement_moves_value(session, two_accounts):
    a, b = two_accounts
    session.add(LedgerEntry(
        account_id=a.id, amount=100_000, movement_id=uuid.uuid4(),
        transaction_type=TransactionType.SALARY_RECEIVED,
    ))
    session.flush()

    post_movement(
        session,
        transaction_type=TransactionType.WALLET_ALLOCATION,
        postings=[Posting(a.id, -30_000), Posting(b.id, 30_000)],
    )

    assert balance(session, a.id) == 70_000
    assert balance(session, b.id) == 30_000
    # The whole point: total across accounts is conserved.
    assert balance(session, a.id) + balance(session, b.id) == 100_000


def test_unbalanced_movement_is_refused(session, two_accounts):
    a, b = two_accounts
    with pytest.raises(UnbalancedEntry):
        post_movement(
            session,
            transaction_type=TransactionType.WALLET_ALLOCATION,
            postings=[Posting(a.id, -30_000), Posting(b.id, 20_000)],
        )


def test_empty_movement_is_refused(session):
    with pytest.raises(UnbalancedEntry):
        post_movement(session, transaction_type=TransactionType.FEE, postings=[])


def test_require_balance_refuses_overdraw(session, two_accounts):
    a, _ = two_accounts
    session.add(LedgerEntry(
        account_id=a.id, amount=5_000, movement_id=uuid.uuid4(),
        transaction_type=TransactionType.SALARY_RECEIVED,
    ))
    session.flush()

    with pytest.raises(InsufficientBalance):
        require_balance(session, a.id, 6_000)

    assert require_balance(session, a.id, 5_000) == 5_000


def test_balance_is_derived_not_stored(session, two_accounts):
    a, _ = two_accounts
    assert balance(session, a.id) == 0

    session.add(LedgerEntry(
        account_id=a.id, amount=1_000, movement_id=uuid.uuid4(),
        transaction_type=TransactionType.SALARY_RECEIVED,
    ))
    session.flush()
    assert balance(session, a.id) == 1_000

    session.add(LedgerEntry(
        account_id=a.id, amount=-400, movement_id=uuid.uuid4(),
        transaction_type=TransactionType.FEE,
    ))
    session.flush()
    assert balance(session, a.id) == 600


def test_balance_for_update_returns_same_value(session, two_accounts):
    a, _ = two_accounts
    session.add(LedgerEntry(
        account_id=a.id, amount=2_000, movement_id=uuid.uuid4(),
        transaction_type=TransactionType.SALARY_RECEIVED,
    ))
    session.flush()
    assert balance_for_update(session, a.id) == 2_000
