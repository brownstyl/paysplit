"""The pay-cycle worker.

Runs outside the request path. It looks for confirmed salaries that have no
execution yet and splits them, one transaction each.

Why a poller rather than a cron keyed to the expected salary date: FR-08 says
the date must not trigger a split. The only trigger is a confirmed payment with
funds available, so "anything confirmed and unsplit" is the whole query. A date
never appears in it.

Run it as its own process:

    uv run python -m paysplit.scheduler.worker

or let it run once and exit with `--once`, which is what a cron/queue would do.
"""

from __future__ import annotations

import argparse
import logging
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from paysplit.db.models import SalaryPayment, SplitExecution
from paysplit.db.session import new_session
from paysplit.providers.base import PaymentProvider
from paysplit.providers.hepaid import HePaidProvider
from paysplit.services.split_service import (
    AlreadyExecuted,
    NotEligible,
    execute_split,
)

log = logging.getLogger("paysplit.worker")

DEFAULT_INTERVAL_SECONDS = 30


def pending_salaries(session: Session, limit: int = 50) -> list[SalaryPayment]:
    """Confirmed salaries with no execution.

    The outer join plus `SplitExecution.id IS NULL` is the "unsplit" test. If a
    previous run crashed mid-split, the transaction rolled back and the row is
    still findings-eligible, which is the behaviour we want.
    """
    return list(
        session.scalars(
            select(SalaryPayment)
            .join(
                SplitExecution,
                SplitExecution.salary_payment_id == SalaryPayment.id,
                isouter=True,
            )
            .where(
                SalaryPayment.confirmed.is_(True),
                SplitExecution.id.is_(None),
            )
            .order_by(SalaryPayment.created_at)
            .limit(limit)
        )
    )


def run_once(provider: PaymentProvider | None = None) -> int:
    """Split everything currently eligible. Returns how many succeeded."""
    provider = provider or HePaidProvider()
    done = 0

    with new_session() as session:
        for salary in pending_salaries(session):
            try:
                execute_split(session, salary=salary, provider=provider, trigger="automatic")
                session.commit()
                done += 1
            except AlreadyExecuted:
                # Another worker won the race. Not an error.
                session.rollback()
                log.info("salary %s already being split", salary.id)
            except NotEligible as exc:
                session.rollback()
                log.warning("salary %s not eligible: %s", salary.id, exc)
            except Exception:
                # Roll back this salary only and keep going: one bad payment
                # must not block every other user's split.
                session.rollback()
                log.exception("split failed for salary %s", salary.id)

    return done


def main() -> None:
    parser = argparse.ArgumentParser(description="PaySplit pay-cycle worker")
    parser.add_argument(
        "--once", action="store_true", help="process the queue once and exit"
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL_SECONDS,
        help="seconds between passes",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )

    if args.once:
        count = run_once()
        log.info("processed %d salary payment(s)", count)
        return

    log.info("worker started, polling every %ds", args.interval)
    while True:
        try:
            count = run_once()
            if count:
                log.info("processed %d salary payment(s)", count)
        except Exception:
            # A failure here is likely the database being briefly unreachable.
            # Log and keep the loop alive rather than dying and needing a human.
            log.exception("worker pass failed")
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
