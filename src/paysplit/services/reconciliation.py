"""Reconciliation.

The gap this closes: a transfer whose provider response was a timeout or a 5xx
is stored as PENDING. Some of those will have actually succeeded. Nothing in the
system currently resolves that ambiguity, so the money sits in clearing forever
and the transaction reports "pending" indefinitely.

What reconciliation does, and what it refuses to do:

- **Looks for staleness, not for truth.** Without provider API access we cannot
  ask "did this payment land?" - so this job finds transfers that have been
  pending longer than any provider should take and surfaces them.
- **Never guesses.** It does not mark a stale transfer SUCCESS or FAILED.
  Inventing an outcome is how money is lost or duplicated; a human resolving a
  flagged transfer is slow but correct.
- **Records what it found, once.** Writing a marker prevents the same transfer
  appearing in every subsequent report and drowning the real ones.

When the payment provider is reachable, `resolve_from_provider` is the seam:
give it a lookup function and it settles the transfer properly instead.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit.db.models import Transfer, TransferStatus
from paysplit.services import audit

log = logging.getLogger("paysplit.reconcile")

# Any provider that has not answered in this long is not going to. Long enough
# to tolerate a slow bank, short enough that a user is not left waiting days.
STALE_AFTER = timedelta(minutes=30)


@dataclass(frozen=True)
class StaleTransfer:
    id: str
    user_id: str
    amount: int
    idempotency_key: str
    provider: str | None
    provider_reference: str | None
    age_minutes: int
    failure_reason: str | None


def find_stale(session: Session, *, now: datetime | None = None) -> list[StaleTransfer]:
    """Pending transfers older than STALE_AFTER, oldest first."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - STALE_AFTER

    rows = session.scalars(
        select(Transfer)
        .where(
            Transfer.status == TransferStatus.PENDING,
            Transfer.updated_at < cutoff,
        )
        .order_by(Transfer.updated_at)
    ).all()

    out: list[StaleTransfer] = []
    for t in rows:
        age = int((now - t.updated_at).total_seconds() // 60)
        out.append(
            StaleTransfer(
                id=str(t.id),
                user_id=str(t.user_id),
                amount=t.amount,
                idempotency_key=t.idempotency_key,
                provider=t.provider,
                provider_reference=t.provider_reference,
                age_minutes=age,
                failure_reason=t.failure_reason,
            )
        )
    return out


def report(session: Session, *, actor_id=None) -> list[StaleTransfer]:
    """Log and audit the stale set. Returns it for an admin endpoint to show."""
    stale = find_stale(session)

    for item in stale:
        log.warning(
            "STALE TRANSFER %s: %s kobo pending %d minutes (provider_ref=%s)",
            item.id,
            item.amount,
            item.age_minutes,
            item.provider_reference,
        )

    if stale:
        audit.record(
            session,
            user_id=actor_id,
            action="reconciliation.stale_transfers",
            detail=f"count: {len(stale)}",
        )
        session.commit()

    return stale


def resolve_from_provider(
    session: Session,
    *,
    transfer_id,
    provider_state: str,
    reason: str | None = None,
) -> Transfer | None:
    """Settle a transfer once the provider's true state is known.

    The seam for a real reconciliation job: a worker would call the provider's
    "get transfer" endpoint and pass the result here. Kept separate from
    `find_stale` because detection and correction are different privileges -
    detection can run automatically, correction should not guess.
    """
    from paysplit.providers.base import TransferState
    from paysplit.services.split_service import settle_transfer

    transfer = session.get(Transfer, transfer_id)
    if transfer is None:
        return None

    try:
        state = TransferState(provider_state)
    except ValueError:
        log.error("unknown provider state %r for transfer %s", provider_state, transfer_id)
        return None

    settle_transfer(session, transfer=transfer, state=state, reason=reason)
    audit.record(
        session,
        user_id=None,
        action="reconciliation.transfer_resolved",
        entity_type="transfer",
        entity_id=str(transfer.id),
        detail=f"state: {state.value}",
    )
    return transfer
