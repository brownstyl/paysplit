"""Request logging with correlation ids.

The scope requires structured logging, health checks and no sensitive data in
logs. This middleware addresses the first and third; `/health` already exists.

What it does, and why each part matters:

- **A request id per request**, echoed in the `X-Request-ID` response header. When
  a user reports "my split failed", the id in their response is the one line to
  grep for.
- **A single access log line** with method, path, status and duration, so
  "which endpoint is slow" is answerable without an APM.
- **No query strings, no bodies, no headers logged.** Tokens live in an
  Authorization header, and a request body contains passwords, BVNs and account
  numbers. Logging the path only is the cheapest way to guarantee none of it
  leaks.
- **A JSON-lines option**, because a log line that is parseable is the difference
  between using logs and not using them.
"""

from __future__ import annotations

import json
import logging
import time
import uuid

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

log = logging.getLogger("paysplit.access")

# Paths whose bodies would be dangerous to log, even indirectly. Recorded as a
# bare path with no query string - none of these use query params for secrets.
_QUIET = {"/health"}


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Attach a request id and emit one structured access line."""

    async def dispatch(self, request: Request, call_next) -> Response:
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        request.state.request_id = request_id

        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            # Log the failure with the id before re-raising. Without this, a 500
            # leaves no correlation between the traceback and the request.
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            _emit(
                level=logging.ERROR,
                request_id=request_id,
                method=request.method,
                path=request.url.path,
                status=500,
                elapsed_ms=elapsed_ms,
                client=request.client.host if request.client else None,
            )
            raise

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        response.headers["X-Request-ID"] = request_id

        _emit(
            level=logging.INFO,
            request_id=request_id,
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            elapsed_ms=elapsed_ms,
            client=request.client.host if request.client else None,
        )
        return response


def _emit(**fields) -> None:
    """Emit one JSON line. Never raises - logging must not break a request."""
    try:
        log.info(json.dumps(fields, separators=(",", ":"), default=str))
    except Exception:  # pragma: no cover
        pass


def init_error_tracking() -> bool:
    """Initialise Sentry if a DSN is configured. Returns whether it initialised.

    Optional by design: error tracking is an observability nicety, and a missing
    SDK or an unreachable DSN must never prevent the service from booting.
    """
    try:
        from paysplit.config import get_settings

        dsn = get_settings().sentry_dsn
    except Exception:  # pragma: no cover - settings already validated elsewhere
        return False

    if not dsn:
        return False

    try:
        import sentry_sdk

        sentry_sdk.init(
            dsn=dsn,
            traces_sample_rate=0.1,
            environment=get_settings().app_env,
            # Never send request bodies: they contain passwords, BVNs and
            # account numbers.
            send_default_pii=False,
            before_send=_scrub,
        )
        log.info("sentry initialised")
        return True
    except ImportError:
        log.warning("SENTRY_DSN is set but sentry-sdk is not installed; skipping")
        return False
    except Exception:  # pragma: no cover
        log.exception("sentry initialisation failed; continuing without it")
        return False


def _scrub(event, hint):  # pragma: no cover - only runs inside sentry
    """Drop anything that could carry credentials or PII."""
    try:
        request = event.get("request") or {}
        request.pop("data", None)
        request.pop("cookies", None)
        headers = request.get("headers") or {}
        for key in ("Authorization", "authorization", "Cookie", "cookie"):
            headers.pop(key, None)
    except Exception:
        pass
    return event


def configure_logging(level: int = logging.INFO) -> None:
    """JSON-ish structured format for access logs, plain for everything else.

    Called from the app entrypoint so `uvicorn` and our own loggers agree on the
    shape. Harmless to call twice.
    """
    root = logging.getLogger("paysplit")
    if getattr(root, "_paysplit_configured", False):
        return

    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    root.addHandler(handler)
    root.setLevel(level)
    root.propagate = False
    root._paysplit_configured = True  # type: ignore[attr-defined]
