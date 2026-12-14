"""Admin authorization tests.

These exist because the failure mode here is silent. A missing `require_admin`
on `/admin/users` does not raise, does not 500, and does not break any other
test — it quietly returns every user's email and balance to whoever asks.

So the assertion is not "admin endpoints work". It is the negative: **a normal
authenticated user gets 404 from every admin route.** That is the property the
whole surface depends on.

The routes are exercised through the FastAPI dependency graph rather than over
HTTP: `require_admin` is a function, and calling it directly proves the guard
without needing a running server or a password.

Need a real Postgres: `require_admin` resolves a `User` row.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytest.importorskip("sqlalchemy")

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from paysplit.auth.deps import require_admin  # noqa: E402
from paysplit.db.models import Account, AccountKind, User  # noqa: E402

DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(
        not DATABASE_URL,
        reason="needs TEST_DATABASE_URL (real Postgres) - resolves a User row",
    ),
]


def _make_user(session: Session, *, is_admin: bool) -> User:
    user = User(
        email=f"admin{uuid.uuid4().hex[:8]}@example.com",
        password_hash="x",
        first_name="A",
        last_name="B",
        email_verified=True,
        is_admin=is_admin,
    )
    session.add(user)
    session.flush()
    session.add(Account(user_id=user.id, kind=AccountKind.PROVIDER_CLEARING))
    session.flush()
    return user


# ------------------------------------------------------- the core property

def test_non_admin_is_refused_with_404_not_403(session):
    """404, not 403.

    403 would confirm that `/admin/*` exists and that this user is simply not
    allowed - which is an invitation to keep probing. 404 says nothing.
    """
    user = _make_user(session, is_admin=False)

    with pytest.raises(HTTPException) as exc:
        require_admin(user)

    assert exc.value.status_code == 404
    assert exc.value.detail == "Not found"


def test_admin_is_allowed_through(session):
    admin = _make_user(session, is_admin=True)
    assert require_admin(admin) is admin


def test_ordinary_user_cannot_see_another_users_admin_status(session):
    """A guard that leaked *why* it refused would defeat the 404."""
    user = _make_user(session, is_admin=False)

    with pytest.raises(HTTPException) as exc:
        require_admin(user)

    body = str(exc.value.detail).lower()
    for word in ("admin", "permission", "forbidden", "role"):
        assert word not in body, f"refusal leaked '{word}'"


# --------------------------------------------- admin pay-in must be gated

def test_admin_pay_in_requires_admin_dependency():
    """Structural check: the pay-in route declares the admin guard.

    This is a cheap regression net. If someone removes
    `Depends(require_admin)` from the pay-in route, the behaviour tests above
    still pass — because they test the guard, not the route. This one fails.
    """
    from paysplit.api import admin as admin_module

    route = next(
        r
        for r in admin_module.router.routes
        if getattr(r, "path", "").endswith("/pay-in")
    )

    dependency_calls = [d.call for d in route.dependant.dependencies]
    assert require_admin in dependency_calls, (
        "admin pay-in route lost its require_admin dependency"
    )


def test_every_admin_route_declares_the_guard():
    """No admin route may exist without the guard - present or future.

    Iterating the router rather than listing paths means a route added later
    without `Depends(require_admin)` fails this test immediately.
    """
    from paysplit.api import admin as admin_module

    unguarded = []
    for route in admin_module.router.routes:
        calls = [d.call for d in getattr(route.dependant, "dependencies", [])]
        if require_admin not in calls:
            unguarded.append(getattr(route, "path", "?"))

    assert unguarded == [], f"admin routes without require_admin: {unguarded}"


# ----------------------------------------- admin cannot invent money

def test_admin_pay_in_goes_through_record_deposit():
    """Admin pay-in must use the same intake as a real salary.

    A bespoke admin path could credit a balance without a ledger movement, or
    skip the once-per-cycle rule. Asserting the import is the cheapest durable
    check that it does not.
    """
    import inspect

    from paysplit.api import admin as admin_module

    source = inspect.getsource(admin_module.admin_pay_in)
    assert "record_deposit(" in source, "admin pay-in bypasses record_deposit"
