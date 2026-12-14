"""One-shot wiring check. Prints a diagnosis, never a secret.

    uv run python scripts/check.py

Checks, in order:
  1. every module imports
  2. settings load (SECRET_KEY, DATABASE_URL present)
  3. the database is reachable and is Postgres
  4. the schema can be created
  5. the split engine runs

Run this before anything else; it turns "it doesn't work" into one specific line.
"""

from __future__ import annotations

import sys
import traceback
from urllib.parse import urlsplit


def step(name: str) -> None:
    print(f"\n=== {name} ===")


def fail(message: str, exc: BaseException | None = None) -> None:
    print(f"FAIL: {message}")
    if exc is not None:
        traceback.print_exception(type(exc), exc, exc.__traceback__, limit=8)
    sys.exit(1)


def main() -> None:
    step("1. imports")
    try:
        import paysplit.api.main  # noqa: F401
        import paysplit.db.models  # noqa: F401
        import paysplit.engine.split  # noqa: F401
        import paysplit.ledger.ledger  # noqa: F401
        import paysplit.providers.hepaid  # noqa: F401
        import paysplit.scheduler.worker  # noqa: F401
        import paysplit.services.split_service  # noqa: F401
    except Exception as exc:
        fail("an import failed - fix this first", exc)
    print("ok: all modules import")

    step("2. settings")
    try:
        from paysplit.config import get_settings

        settings = get_settings()
    except Exception as exc:
        fail("settings did not load (missing SECRET_KEY or DATABASE_URL in .env?)", exc)

    if not settings.secret_key:
        fail("SECRET_KEY is empty")
    print(f"ok: SECRET_KEY set ({len(settings.secret_key)} chars)")

    url = settings.database_url
    parts = urlsplit(url.replace("+psycopg", ""))
    print(f"ok: DATABASE_URL host={parts.hostname} port={parts.port} db={parts.path.lstrip('/')}")

    step("3. database reachable")
    try:
        from sqlalchemy import text

        from paysplit.db.session import get_engine

        engine = get_engine()
        with engine.connect() as conn:
            version = conn.execute(text("SELECT version()")).scalar_one()
            print(f"ok: {str(version).split(',')[0]}")
    except Exception as exc:
        fail("cannot reach the database - check the connection string, password, and network", exc)

    step("4. schema")
    try:
        from paysplit.db.models import Base, User

        Base.metadata.create_all(engine)

        from sqlalchemy import func, select
        from sqlalchemy.orm import Session

        with Session(engine) as session:
            existing = session.execute(
                select(func.count()).select_from(User)
            ).scalar_one()
        print(f"ok: {len(Base.metadata.tables)} tables created/verified ({existing} users so far)")
    except Exception as exc:
        fail("schema creation failed", exc)

    step("5. split engine")
    try:
        from paysplit.engine.split import run_split

        result = run_split(
            60_000_000,
            [
                {"name": "tithe", "method": "percent", "value": 10, "priority": 1},
                {"name": "mum", "method": "fixed", "value": 10_000_000, "priority": 2},
                {"name": "too_big", "method": "fixed", "value": 90_000_000, "priority": 3},
            ],
        )
        assert result["allocations"] == {"tithe": 6_000_000, "mum": 10_000_000}, result
        assert result["status"] == "partially_completed", result
        assert result["remaining"] == 44_000_000, result
        print("ok: 10% + 100k allocated, oversized rule skipped, remainder kept")
    except Exception as exc:
        fail("split engine produced an unexpected result", exc)

    print("\nAll checks passed.")


if __name__ == "__main__":
    main()
