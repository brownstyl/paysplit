"""Event notifications (FR-24).

What the PRD asks to be emailed, and the deliberate limits:

| Event | Sent? | Why |
|---|---|---|
| Split executed (full or partial) | yes | the user needs to know what moved |
| Transfer failed | yes | money did not arrive; silence would be alarming |
| Verification result | yes | gates everything else |
| Salary received | yes | the trigger for everything |
| Upcoming scheduled split | no | nothing is scheduled from the expected date; sending it would imply otherwise |

Two rules that matter more than the templates:

- **Never raise.** A notification is a side effect of a completed financial
  action. If the mail server is down, the split still happened, and a failed
  email must not roll back money.
- **No sensitive detail.** No full account numbers, no balances of other
  accounts, no verification tokens. An email is stored and forwarded; treat it
  as public.

Amounts are formatted from kobo with integer division, so a notification can
never disagree with the ledger by a rounding error.
"""

from __future__ import annotations

import logging

from paysplit.db.models import SalaryPayment, SplitExecution, Transfer
from paysplit.services import email

log = logging.getLogger("paysplit.notify")


def _naira(kobo: int) -> str:
    whole, remainder = divmod(abs(kobo), 100)
    return f"₦{whole:,}.{remainder:02d}"


def split_completed(*, user, execution: SplitExecution) -> bool:
    """Tell the user what a split did, in plain numbers."""
    status_text = {
        "successful": "completed",
        "partially_completed": "partly completed",
        "failed": "could not complete",
        "pending": "is still processing",
    }.get(execution.status.value, execution.status.value)

    body = (
        f"Hi {user.first_name},\n\n"
        f"Your salary split for {execution.pay_cycle} {status_text}.\n\n"
        f"  Salary:    {_naira(execution.salary_amount)}\n"
        f"  Allocated: {_naira(execution.allocated_total)}\n"
        f"  Left in your salary account: {_naira(execution.remaining)}\n\n"
        "Open the app to see which rules ran and which were skipped.\n"
    )

    return email.send(
        to=user.email,
        subject=f"Salary split {status_text} — {_naira(execution.allocated_total)} allocated",
        text=body,
    )


def salary_received(*, user, salary: SalaryPayment) -> bool:
    return email.send(
        to=user.email,
        subject=f"Salary received — {_naira(salary.amount)}",
        text=(
            f"Hi {user.first_name},\n\n"
            f"We received {_naira(salary.amount)} into your PaySplit salary "
            f"account for {salary.pay_cycle}.\n"
            "Your split rules will run automatically.\n"
        ),
    )


def transfer_failed(*, user, transfer: Transfer) -> bool:
    """Sent when money did not arrive. Says what happened and what happens next."""
    return email.send(
        to=user.email,
        subject="A PaySplit transfer could not be completed",
        text=(
            f"Hi {user.first_name},\n\n"
            f"A transfer of {_naira(transfer.amount)} could not be completed.\n"
            f"Reason: {transfer.failure_reason or 'the payment provider declined it'}.\n\n"
            "The money has been returned to your salary account. You can run the "
            "split again when you are ready.\n"
        ),
    )


def verification_approved(*, user) -> bool:
    return email.send(
        to=user.email,
        subject="Your PaySplit identity check is approved",
        text=(
            f"Hi {user.first_name},\n\n"
            "Your identity verification was approved. You can now add destinations, "
            "activate split rules and receive salary.\n"
        ),
    )


def verification_rejected(*, user, reason: str | None = None) -> bool:
    return email.send(
        to=user.email,
        subject="Your PaySplit identity check needs attention",
        text=(
            f"Hi {user.first_name},\n\n"
            "We could not complete your identity verification"
            f"{f': {reason}' if reason else '.'}\n\n"
            "You can try again from the app.\n"
        ),
    )
