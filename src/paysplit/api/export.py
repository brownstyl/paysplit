"""User data export (§6 Data & privacy).

One JSON document containing everything we hold about the caller, so a deletion
or portability request can be served without a database console.

Two deliberate limits:

- **Identifiers stay masked.** The export is a copy of what the user can already
  see in the app, not a dump of raw PII. A BVN is not ours to hand out, even to
  its owner through an unauthenticated-in-spirit endpoint.
- **Bounded.** Ledger-derived history is capped per section. A complete history
  is what `/statements` is for; this is a disclosure document, not a backup.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from paysplit.auth.deps import require_verified_user
from paysplit.db.models import (
    Account,
    Beneficiary,
    LedgerEntry,
    Notification,
    SalaryPayment,
    SplitAllocation,
    SplitExecution,
    SplitRule,
    User,
    Wallet,
)
from paysplit.db.session import get_session
from paysplit.ledger.ledger import balance

router = APIRouter(tags=["privacy"])

MAX_ROWS = 500


def _mask(account_number: str) -> str:
    if len(account_number) <= 4:
        return "*" * len(account_number)
    return "*" * (len(account_number) - 4) + account_number[-4:]


@router.get("/me/export")
def export_my_data(
    session: Session = Depends(get_session),
    user: User = Depends(require_verified_user),
    limit: int = Query(MAX_ROWS, ge=1, le=MAX_ROWS),
) -> dict:
    """Everything tied to the authenticated user, in one response."""
    accounts = list(session.scalars(select(Account).where(Account.user_id == user.id)))

    wallets = list(session.scalars(select(Wallet).where(Wallet.user_id == user.id)))
    beneficiaries = list(
        session.scalars(select(Beneficiary).where(Beneficiary.user_id == user.id))
    )
    rules = list(session.scalars(select(SplitRule).where(SplitRule.user_id == user.id)))
    payments = list(
        session.scalars(
            select(SalaryPayment)
            .where(SalaryPayment.user_id == user.id)
            .order_by(SalaryPayment.created_at.desc())
            .limit(limit)
        )
    )
    executions = list(
        session.scalars(
            select(SplitExecution)
            .where(SplitExecution.user_id == user.id)
            .order_by(SplitExecution.created_at.desc())
            .limit(limit)
        )
    )
    notifications = list(
        session.scalars(
            select(Notification)
            .where(Notification.user_id == user.id)
            .order_by(Notification.created_at.desc())
            .limit(limit)
        )
    )

    # Ledger history, grouped by movement so the export shows one row per
    # transaction rather than one per double-entry leg.
    account_ids = [a.id for a in accounts]
    movements = []
    if account_ids:
        rows = session.execute(
            select(
                LedgerEntry.movement_id,
                LedgerEntry.transaction_type,
                func.max(func.abs(LedgerEntry.amount)).label("amount"),
                func.max(LedgerEntry.currency).label("currency"),
                func.max(LedgerEntry.reference).label("reference"),
                func.max(LedgerEntry.description).label("description"),
                func.max(LedgerEntry.created_at).label("created_at"),
            )
            .where(LedgerEntry.account_id.in_(account_ids))
            .group_by(LedgerEntry.movement_id, LedgerEntry.transaction_type)
            .order_by(func.max(LedgerEntry.created_at).desc())
            .limit(limit)
        ).all()
        movements = [
            {
                "movement_id": str(r.movement_id),
                "type": r.transaction_type.value,
                "amount": int(r.amount),
                "currency": r.currency,
                "reference": r.reference,
                "description": r.description,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]

    # Allocations for the exported executions, keyed by execution.
    execution_ids = [e.id for e in executions]
    allocations_by_execution: dict[str, list[dict]] = {str(e.id): [] for e in executions}
    if execution_ids:
        for a in session.scalars(
            select(SplitAllocation).where(SplitAllocation.execution_id.in_(execution_ids))
        ):
            allocations_by_execution.setdefault(str(a.execution_id), []).append(
                {
                    "rule_name": a.rule_name,
                    "destination_type": a.destination_type,
                    "requested": a.requested,
                    "allocated": a.allocated,
                    "status": a.status,
                    "reason": a.reason,
                }
            )

    return {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "profile": {
            "id": str(user.id),
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "country": user.country,
            "phone": user.phone,
            "email_verified": user.email_verified,
            "kyc_status": user.kyc_status.value,
            "kyc_provider": user.kyc_provider,
            "expected_salary_day": user.expected_salary_day,
        },
        "accounts": [
            {
                "id": str(a.id),
                "kind": a.kind.value,
                "currency": a.currency,
                "balance": balance(session, a.id),
                "account_number_masked": _mask(a.account_number) if a.account_number else None,
                "bank_name": a.bank_name,
            }
            for a in accounts
        ],
        "wallets": [
            {
                "id": str(w.id),
                "name": w.name,
                "category": w.category,
                "target_amount": w.target_amount,
                "balance": balance(session, w.account_id),
                "description": w.description,
            }
            for w in wallets
        ],
        "beneficiaries": [
            {
                "id": str(b.id),
                "name": b.name,
                "category": b.category,
                "bank_name": b.bank_name,
                "account_number_masked": _mask(b.account_number),
                "account_name": b.account_name,
            }
            for b in beneficiaries
        ],
        "split_rules": [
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
        "salary_payments": [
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
        "split_executions": [
            {
                "id": str(e.id),
                "pay_cycle": e.pay_cycle,
                "trigger": e.trigger,
                "salary_amount": e.salary_amount,
                "allocated_total": e.allocated_total,
                "remaining": e.remaining,
                "status": e.status.value,
                "created_at": e.created_at.isoformat(),
                "allocations": allocations_by_execution.get(str(e.id), []),
            }
            for e in executions
        ],
        "transactions": movements,
        "notifications": [
            {
                "id": str(n.id),
                "event": n.event,
                "title": n.title,
                "created_at": n.created_at.isoformat(),
            }
            for n in notifications
        ],
        "notes": {
            "rows_per_section": limit,
            "identifiers": "Account numbers are masked; BVN/NIN are never stored in readable form.",
        },
    }
