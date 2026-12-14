"""Admin surface (FR-29 → FR-33).

Security decisions worth stating up front, because this is the part of an API
that can see everyone's money:

1. **Admin is a role on the user row, not a separate table.** One identity
   system, one password policy, one audit trail. A parallel `admins` table
   doubles the places a session bug can hide.
2. **Every route depends on `require_admin`,** which returns 404 - not 403 - to
   a non-admin. An ordinary user should not learn that `/admin/*` exists.
3. **Admin actions are audited with the admin's own id,** so "who looked at
   this user's ledger" is answerable.
4. **Admin pay-in credits the user's salary account through the same ledger
   path as a real deposit.** The money is real in the books; only the provider
   call is simulated. An admin cannot invent money that the ledger can't balance.
5. **No PII beyond what the PRD allows.** Account numbers stay masked; there is
   no endpoint that returns a BVN or a password hash.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from paysplit.auth.deps import require_admin
from paysplit.db.models import (
    Account,
    AccountKind,
    KycStatus,
    SalaryPayment,
    SplitExecution,
    SplitRule,
    User,
    Wallet,
)
from paysplit.db.session import get_session
from paysplit.ledger.ledger import balance
from paysplit.providers.base import PaymentProvider
from paysplit.providers.hepaid import HePaidProvider
from paysplit.services import audit
from paysplit.services.accounts import ensure_salary_account
from paysplit.services.deposits import record_deposit
from paysplit.services.split_service import (
    InsufficientBalance,
    NotEligible,
)

router = APIRouter(prefix="/admin", tags=["admin"])


def get_payment_provider() -> PaymentProvider:
    return HePaidProvider()


# ---------------------------------------------------------------- schemas

class AdminStatsOut(BaseModel):
    total_users: int
    verified_users: int
    unverified_users: int
    kyc_approved: int
    total_salary_confirmed: int  # kobo, sum of confirmed salary payments


class AdminUserOut(BaseModel):
    id: str
    email: str
    first_name: str
    last_name: str
    email_verified: bool
    kyc_status: str
    has_salary_account: bool
    salary_balance: int
    payin_eligible: bool
    created_at: str


class AdminTransactionOut(BaseModel):
    id: str
    user_id: str
    user_email: str
    provider_reference: str
    amount: int
    pay_cycle: str
    confirmed: bool
    created_at: str


class AdminPayInIn(BaseModel):
    amount: int = Field(gt=0, le=1_000_000_000, description="Kobo")
    run_split: bool = True


class AdminPayInOut(BaseModel):
    salary_reference: str
    user_id: str
    amount: int
    salary_balance: int
    split_status: str | None = None
    allocated_total: int | None = None
    remaining: int | None = None
    unallocated_reason: str | None = None


class AdminProfileIn(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, min_length=7, max_length=20)


# ---------------------------------------------------------------- stats

@router.get("/stats", response_model=AdminStatsOut)
def platform_stats(
    session: Session = Depends(get_session),
    admin: User = Depends(require_admin),
) -> AdminStatsOut:
    total = session.scalar(select(func.count()).select_from(User)) or 0
    verified = session.scalar(
        select(func.count()).select_from(User).where(User.email_verified.is_(True))
    ) or 0
    approved = session.scalar(
        select(func.count()).select_from(User).where(User.kyc_status == KycStatus.APPROVED)
    ) or 0
    salary_total = session.scalar(
        select(func.coalesce(func.sum(SalaryPayment.amount), 0)).where(
            SalaryPayment.confirmed.is_(True)
        )
    ) or 0

    return AdminStatsOut(
        total_users=int(total),
        verified_users=int(verified),
        unverified_users=int(total - verified),
        kyc_approved=int(approved),
        total_salary_confirmed=int(salary_total),
    )


# ---------------------------------------------------------------- users

def _salary_account(session: Session, user_id: uuid.UUID) -> Account | None:
    return session.scalars(
        select(Account).where(
            Account.user_id == user_id, Account.kind == AccountKind.SALARY
        )
    ).first()


@router.get("/users", response_model=list[AdminUserOut])
def list_users(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    if_verified: bool | None = Query(None, alias="verified"),
    search: str | None = Query(None, max_length=100),
    session: Session = Depends(get_session),
    admin: User = Depends(require_admin),
) -> list[AdminUserOut]:
    query = select(User).order_by(User.created_at.desc())

    if if_verified is not None:
        query = query.where(User.email_verified.is_(if_verified))
    if search:
        like = f"%{search.lower()}%"
        query = query.where(
            func.lower(User.email).like(like) | func.lower(User.first_name).like(like)
        )

    users = session.scalars(query.limit(limit).offset(offset)).all()
    out: list[AdminUserOut] = []

    for u in users:
        account = _salary_account(session, u.id)
        # FR-30: only a verified user with a provisioned account is eligible for
        # a test pay-in. The reason is surfaced so the UI can explain it.
        eligible = bool(u.email_verified and account is not None)
        out.append(
            AdminUserOut(
                id=str(u.id),
                email=u.email,
                first_name=u.first_name,
                last_name=u.last_name,
                email_verified=u.email_verified,
                kyc_status=u.kyc_status.value,
                has_salary_account=account is not None,
                salary_balance=balance(session, account.id) if account else 0,
                payin_eligible=eligible,
                created_at=u.created_at.isoformat(),
            )
        )
    return out


@router.get("/users/{user_id}")
def user_detail(
    user_id: uuid.UUID,
    session: Session = Depends(get_session),
    admin: User = Depends(require_admin),
) -> dict:
    """Everything about one user the PRD allows an admin to see (FR-30/31)."""
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    account = _salary_account(session, user.id)

    wallets = session.scalars(
        select(Wallet).where(Wallet.user_id == user.id)
    ).all()
    rules = session.scalars(
        select(SplitRule)
        .where(SplitRule.user_id == user.id)
        .order_by(SplitRule.priority)
    ).all()
    executions = session.scalars(
        select(SplitExecution)
        .where(SplitExecution.user_id == user.id)
        .order_by(SplitExecution.created_at.desc())
        .limit(20)
    ).all()
    payments = session.scalars(
        select(SalaryPayment)
        .where(SalaryPayment.user_id == user.id)
        .order_by(SalaryPayment.created_at.desc())
        .limit(20)
    ).all()

    # Reading another person's financial record is exactly the kind of action
    # FR-26 means by "sensitive" - record who looked.
    audit.record(
        session,
        user_id=admin.id,
        action="admin.user_viewed",
        entity_type="user",
        entity_id=str(user.id),
    )
    session.commit()

    return {
        "user": {
            "id": str(user.id),
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email_verified": user.email_verified,
            "kyc_status": user.kyc_status.value,
            "country": user.country,
            "phone": user.phone,
            "created_at": user.created_at.isoformat(),
        },
        "salary_account": (
            {
                "account_number": account.account_number,
                "bank_name": account.bank_name,
                "balance": balance(session, account.id),
                "currency": account.currency,
            }
            if account
            else None
        ),
        "wallets": [
            {
                "id": str(w.id),
                "name": w.name,
                "category": w.category,
                "target_amount": w.target_amount,
                "balance": balance(session, w.account_id),
            }
            for w in wallets
        ],
        "rules": [
            {
                "id": str(r.id),
                "name": r.name,
                "method": r.method.value,
                "value": r.value,
                "priority": r.priority,
                "status": r.status.value,
                "wallet_id": str(r.wallet_id) if r.wallet_id else None,
                "beneficiary_id": str(r.beneficiary_id) if r.beneficiary_id else None,
            }
            for r in rules
        ],
        "recent_executions": [
            {
                "id": str(e.id),
                "pay_cycle": e.pay_cycle,
                "trigger": e.trigger,
                "salary_amount": e.salary_amount,
                "allocated_total": e.allocated_total,
                "remaining": e.remaining,
                "status": e.status.value,
                "created_at": e.created_at.isoformat(),
            }
            for e in executions
        ],
        "recent_salary_payments": [
            {
                "id": str(p.id),
                "provider_reference": p.provider_reference,
                "amount": p.amount,
                "pay_cycle": p.pay_cycle,
                "confirmed": p.confirmed,
                "created_at": p.created_at.isoformat(),
            }
            for p in payments
        ],
    }


# ---------------------------------------------------------------- pay-in

@router.post("/users/{user_id}/pay-in", response_model=AdminPayInOut)
def admin_pay_in(
    user_id: uuid.UUID,
    payload: AdminPayInIn,
    session: Session = Depends(get_session),
    admin: User = Depends(require_admin),
    provider: PaymentProvider = Depends(get_payment_provider),
) -> AdminPayInOut:
    """Credit a user's salary account and optionally run their split (FR-32).

    Uses `record_deposit`, the same function a real salary arrival uses, so the
    admin path cannot diverge from the customer path on deduplication, ledger
    posting, or the once-per-cycle rule.

    Eligibility is checked here rather than trusted from the client: only a
    verified user with a salary account can receive a pay-in.
    """
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    if not user.email_verified:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "User has not verified their email address"
        )

    account = ensure_salary_account(session, user)

    from paysplit.services.accounts import new_reference

    reference = new_reference("admin_payin")
    cycle = datetime.now(timezone.utc).strftime("%Y-%m")

    result = record_deposit(
        session,
        user=user,
        provider_reference=reference,
        amount=payload.amount,
        pay_cycle=cycle,
        provider=provider,
        run_split=payload.run_split,
        description=f"Admin test pay-in by {admin.email}",
    )

    if result.duplicate:  # pragma: no cover - reference is freshly generated
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Duplicate reference")

    audit.record(
        session,
        user_id=admin.id,
        action="admin.pay_in",
        entity_type="user",
        entity_id=str(user.id),
        detail=f"amount_kobo: {payload.amount}, reference: {reference}",
    )
    session.commit()

    execution = result.execution
    return AdminPayInOut(
        salary_reference=reference,
        user_id=str(user.id),
        amount=payload.amount,
        salary_balance=balance(session, account.id),
        split_status=execution.status.value if execution else None,
        allocated_total=execution.allocated_total if execution else None,
        remaining=execution.remaining if execution else None,
        unallocated_reason=result.unallocated_reason,
    )


# ------------------------------------------------------- transactions

@router.get("/salary-transactions", response_model=list[AdminTransactionOut])
def all_salary_transactions(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user_id: uuid.UUID | None = Query(None),
    session: Session = Depends(get_session),
    admin: User = Depends(require_admin),
) -> list[AdminTransactionOut]:
    """Platform-wide salary receipts (FR-31)."""
    query = (
        select(SalaryPayment, User.email)
        .join(User, User.id == SalaryPayment.user_id)
        .order_by(SalaryPayment.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    if user_id:
        query = query.where(SalaryPayment.user_id == user_id)

    return [
        AdminTransactionOut(
            id=str(p.id),
            user_id=str(p.user_id),
            user_email=email,
            provider_reference=p.provider_reference,
            amount=p.amount,
            pay_cycle=p.pay_cycle,
            confirmed=p.confirmed,
            created_at=p.created_at.isoformat(),
        )
        for p, email in session.execute(query).all()
    ]


# ------------------------------------------------------------ settings

@router.get("/reconciliation/stale-transfers")
def stale_transfers(
    session: Session = Depends(get_session),
    admin: User = Depends(require_admin),
) -> list[dict]:
    """Transfers stuck in PENDING longer than any provider should take.

    Detection only. Nothing is resolved here, deliberately - marking a stale
    transfer succeeded or failed without asking the provider is how money is
    lost or paid twice. See services/reconciliation.py.
    """
    from paysplit.services import reconciliation

    stale = reconciliation.report(session, actor_id=admin.id)
    return [
        {
            "transfer_id": s.id,
            "user_id": s.user_id,
            "amount": s.amount,
            "idempotency_key": s.idempotency_key,
            "provider": s.provider,
            "provider_reference": s.provider_reference,
            "age_minutes": s.age_minutes,
            "last_error": s.failure_reason,
            "needs": "provider lookup to resolve",
        }
        for s in stale
    ]


@router.patch("/me")
def update_admin_profile(
    payload: AdminProfileIn,
    session: Session = Depends(get_session),
    admin: User = Depends(require_admin),
) -> dict[str, str]:
    """Admin's own profile (FR-33). Password changes go through reset-password."""
    if payload.first_name is not None:
        admin.first_name = payload.first_name
    if payload.last_name is not None:
        admin.last_name = payload.last_name
    if payload.phone is not None:
        admin.phone = payload.phone.replace(" ", "").replace("-", "")

    audit.record(
        session,
        user_id=admin.id,
        action="admin.profile_updated",
        entity_type="user",
        entity_id=str(admin.id),
    )
    session.commit()
    return {"status": "updated", "email": admin.email}


@router.get("/me")
def admin_me(admin: User = Depends(require_admin)) -> dict[str, str | bool | None]:
    return {
        "id": str(admin.id),
        "email": admin.email,
        "first_name": admin.first_name,
        "last_name": admin.last_name,
        "phone": admin.phone,
        "is_admin": admin.is_admin,
    }
