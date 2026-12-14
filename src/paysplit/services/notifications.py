"""Notifications: in-app feed plus email (FR-24).

The one design decision that matters here:

**Notifications are written on their own session, never the caller's.** A split
service or webhook is mid-transaction when it notifies. If that insert shared the
transaction and failed - a missing table, a column drift - it would abort the
caller's transaction and turn a completed salary split into a 500 with the money
unmoved. A notification is informational; it must never be able to do that.

Consequence, accepted deliberately: a notification can exist for an action that
was later rolled back. For a "your split completed" message that is a cosmetic
inaccuracy; the alternative loses money. Wrong in the cheap direction.

Preferences store opt-OUTS only: no row means email is enabled, so the mandatory
notices arrive without the user configuring anything.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select

from paysplit.db.models import Notification, NotificationPreference, SalaryPayment, SplitExecution, Transfer, User
from paysplit.db.session import new_session
from paysplit.services import email

log = logging.getLogger("paysplit.notify")

# Stable event keys. The API exposes these so a client can render icons and a
# user can opt out per event.
EVENT_SPLIT_COMPLETED = "split_completed"
EVENT_SALARY_RECEIVED = "salary_received"
EVENT_TRANSFER_FAILED = "transfer_failed"
EVENT_KYC_APPROVED = "kyc_approved"
EVENT_KYC_REJECTED = "kyc_rejected"
EVENT_SECURITY_LOGIN = "security_login"

ALL_EVENTS = (
    EVENT_SPLIT_COMPLETED,
    EVENT_SALARY_RECEIVED,
    EVENT_TRANSFER_FAILED,
    EVENT_KYC_APPROVED,
    EVENT_KYC_REJECTED,
    EVENT_SECURITY_LOGIN,
)


def _naira(kobo: int) -> str:
    """Format kobo as naira with integer arithmetic only."""
    whole, remainder = divmod(abs(kobo), 100)
    return f"₦{whole:,}.{remainder:02d}"


def notify(
    *,
    user_id: uuid.UUID,
    user_email: str,
    user_first_name: str,
    event: str,
    title: str,
    body: str,
    email_subject: str | None = None,
    email_text: str | None = None,
    email_html: str | None = None,
) -> bool:
    """Record an in-app notification and, if permitted, email it.

    Takes plain values rather than ORM objects on purpose: the caller's session
    may be mid-transaction, and this function opens its own. Passing a detached
    ORM instance across sessions risks lazy-load errors at exactly the wrong
    moment.

    Returns True if the in-app notification was stored. Never raises.
    """
    stored = False

    try:
        with new_session() as session:
            session.add(
                Notification(
                    user_id=user_id, event=event, title=title, body=body
                )
            )
            session.commit()
            stored = True
    except Exception:  # pragma: no cover - notification must never break a flow
        log.exception("could not store notification event=%s user=%s", event, user_id)
        return False

    if not email_subject:
        return stored

    try:
        with new_session() as session:
            pref = session.scalars(
                select(NotificationPreference).where(
                    NotificationPreference.user_id == user_id,
                    NotificationPreference.event == event,
                )
            ).first()
            if pref is not None and not pref.email_enabled:
                return stored
    except Exception:  # pragma: no cover
        # If preference lookup fails, err on sending: these are the notices the
        # PRD marks mandatory.
        log.exception("preference lookup failed for event=%s; sending anyway", event)

    try:
        email.send(
            to=user_email,
            subject=email_subject,
            text=email_text or body,
            html=email_html,
        )
    except Exception:  # pragma: no cover
        log.exception("email send failed for event=%s user=%s", event, user_id)

    return stored


# ---------------------------------------------------------------- events


def split_completed(*, user: User, execution: SplitExecution) -> None:
    status_text = {
        "successful": "completed",
        "partially_completed": "partly completed",
        "failed": "could not complete",
        "pending": "is still processing",
    }.get(execution.status.value, execution.status.value)

    amount = _naira(execution.allocated_total)
    body = (
        f"Your salary split for {execution.pay_cycle} {status_text}. "
        f"{amount} allocated, {_naira(execution.remaining)} left in your salary account."
    )

    notify(
        user_id=user.id,
        user_email=user.email,
        user_first_name=user.first_name,
        event=EVENT_SPLIT_COMPLETED,
        title=f"Salary split {status_text}",
        body=body,
        email_subject=f"Salary split {status_text} — {amount} allocated",
        email_text=(
            f"Hi {user.first_name},\n\n"
            f"Your salary split for {execution.pay_cycle} {status_text}.\n\n"
            f"  Salary:    {_naira(execution.salary_amount)}\n"
            f"  Allocated: {amount}\n"
            f"  Left in your salary account: {_naira(execution.remaining)}\n\n"
            "Open the app to see which rules ran and which were skipped.\n"
        ),
    )


def salary_received(*, user: User, salary: SalaryPayment) -> None:
    amount = _naira(salary.amount)
    notify(
        user_id=user.id,
        user_email=user.email,
        user_first_name=user.first_name,
        event=EVENT_SALARY_RECEIVED,
        title=f"Salary received — {amount}",
        body=f"We received {amount} for {salary.pay_cycle}. Your split rules will run automatically.",
        email_subject=f"Salary received — {amount}",
        email_text=(
            f"Hi {user.first_name},\n\n"
            f"We received {amount} into your PaySplit salary account for {salary.pay_cycle}.\n"
            "Your split rules will run automatically.\n"
        ),
    )


def transfer_failed(*, user: User, transfer: Transfer) -> None:
    amount = _naira(transfer.amount)
    reason = transfer.failure_reason or "the payment provider declined it"
    notify(
        user_id=user.id,
        user_email=user.email,
        user_first_name=user.first_name,
        event=EVENT_TRANSFER_FAILED,
        title="A transfer could not be completed",
        body=f"A transfer of {amount} failed. The money was returned to your salary account.",
        email_subject="A PaySplit transfer could not be completed",
        email_text=(
            f"Hi {user.first_name},\n\n"
            f"A transfer of {amount} could not be completed.\n"
            f"Reason: {reason}.\n\n"
            "The money has been returned to your salary account. You can run the "
            "split again when you are ready.\n"
        ),
    )


def verification_approved(*, user: User) -> None:
    notify(
        user_id=user.id,
        user_email=user.email,
        user_first_name=user.first_name,
        event=EVENT_KYC_APPROVED,
        title="Identity check approved",
        body="Your identity verification was approved. You can now receive salary and activate rules.",
        email_subject="Your PaySplit identity check is approved",
        email_text=(
            f"Hi {user.first_name},\n\n"
            "Your identity verification was approved. You can now add destinations, "
            "activate split rules and receive salary.\n"
        ),
    )


def verification_rejected(*, user: User, reason: str | None = None) -> None:
    notify(
        user_id=user.id,
        user_email=user.email,
        user_first_name=user.first_name,
        event=EVENT_KYC_REJECTED,
        title="Identity check needs attention",
        body=f"We could not complete your identity verification{f': {reason}' if reason else '.'}",
        email_subject="Your PaySplit identity check needs attention",
        email_text=(
            f"Hi {user.first_name},\n\n"
            "We could not complete your identity verification"
            f"{f': {reason}' if reason else '.'}\n\n"
            "You can try again from the app.\n"
        ),
    )


def security_login(*, user: User) -> None:
    """New-login alert (FR-24 lists new-login/security alerts)."""
    notify(
        user_id=user.id,
        user_email=user.email,
        user_first_name=user.first_name,
        event=EVENT_SECURITY_LOGIN,
        title="New sign-in to your account",
        body="A new sign-in to your PaySplit account was recorded.",
        email_subject="New sign-in to your PaySplit account",
        email_text=(
            f"Hi {user.first_name},\n\n"
            "A new sign-in to your PaySplit account was recorded.\n"
            "If this wasn't you, reset your password immediately.\n"
        ),
    )
