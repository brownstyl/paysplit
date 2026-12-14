"""Application entrypoint."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from paysplit.api.admin import router as admin_router
from paysplit.api.auth import router as auth_router
from paysplit.api.dashboard import router as dashboard_router
from paysplit.api.destinations import router as destinations_router
from paysplit.api.export import router as export_router
from paysplit.api.kyc import router as kyc_router
from paysplit.api.notifications_api import router as notifications_router
from paysplit.api.receipts import router as receipts_router
from paysplit.api.sandbox import router as sandbox_router
from paysplit.api.splits import router as splits_router
from paysplit.api.transactions import router as transactions_router
from paysplit.api.wallet_moves import router as wallet_moves_router
from paysplit.api.webhooks import router as webhooks_router
from paysplit.config import get_settings
from paysplit.services.logging_setup import (
    RequestContextMiddleware,
    configure_logging,
    init_error_tracking,
)

configure_logging()
init_error_tracking()

log = logging.getLogger("paysplit")
settings = get_settings()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Create the schema on boot when explicitly asked.

    `create_all` is idempotent: it creates missing tables and leaves existing
    ones alone. It is not a migration strategy — it won't alter a column that
    changed type — which is why it's behind a flag rather than always on. For
    the demo it means a fresh database comes up working instead of answering
    every request with `relation "users" does not exist`.
    """
    if settings.auto_create_schema:
        from paysplit.db.models import Base
        from paysplit.db.session import get_engine

        Base.metadata.create_all(get_engine())
        log.warning(
            "AUTO_CREATE_SCHEMA is on: schema created/verified at startup. "
            "This creates missing tables only - run scripts/*.sql for column changes."
        )

    # Configuration that fails silently is worth shouting about once, at boot,
    # where it appears in the deploy log rather than as a mystery "no email".
    if not settings.smtp_password:
        log.error(
            "SMTP_PASSWORD is empty: verification and transactional email will "
            "NOT be sent. Set it in the host's environment variables."
        )
    if "localhost" in settings.public_base_url or "127.0.0.1" in settings.public_base_url:
        log.warning(
            "PUBLIC_BASE_URL is %s: links in emails will not be reachable from a "
            "mail client. Set it to this service's public URL.",
            settings.public_base_url,
        )
    if settings.expose_verification_token:
        log.error(
            "EXPOSE_VERIFICATION_TOKEN is on: verification tokens are returned in "
            "API responses. Development only."
        )

    yield


app = FastAPI(
    title="PaySplit API",
    version="0.1.0",
    description=(
        "Automatic salary splitting. Salary lands in a dedicated virtual "
        "account, confirmed rules run in priority order, and every movement "
        "is recorded in a double-entry ledger."
    ),
    lifespan=lifespan,
)

app.add_middleware(RequestContextMiddleware)

app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(dashboard_router)
app.include_router(destinations_router)
app.include_router(export_router)
app.include_router(kyc_router)
app.include_router(notifications_router)
app.include_router(splits_router)
app.include_router(transactions_router)
app.include_router(wallet_moves_router)
app.include_router(receipts_router)
app.include_router(sandbox_router)
app.include_router(webhooks_router)


@app.get("/health", tags=["meta"])
def health() -> dict[str, str]:
    return {"status": "ok"}
