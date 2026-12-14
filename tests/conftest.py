"""Shared test configuration.

Two jobs:

1. **Safety.** The DB tests drop and recreate every table, so this refuses to
   run unless the URL's *database name* clearly looks like a test database (or
   points at localhost). Falling back to DATABASE_URL would aim that at app data.

2. **One engine for the whole session.** Each test used to build and dispose its
   own engine, which meant a TCP + TLS handshake to Supabase per test. That is
   slow, and against a remote database it is also flaky: the connect step times
   out intermittently, which reads as a random failure in an unrelated test.

The `session` fixture here is used by every DB test module; they no longer define
their own.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_env_file() -> None:
    """Put TEST_DATABASE_URL from `.env` into os.environ.

    pytest does not read `.env`, and pydantic-settings only does so when
    `get_settings()` is called — which these tests never call. Without this, a
    configured URL is silently invisible and every DB test skips.
    Only this one key is loaded; other values are secrets with no business in
    the test process.
    """
    env_path = ROOT / ".env"
    if not env_path.exists():
        return

    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key == "TEST_DATABASE_URL" and key not in os.environ:
            os.environ[key] = value


_load_env_file()

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


def _database_name(url: str) -> str:
    path = url.split("?", 1)[0].rstrip("/")
    return path.rsplit("/", 1)[-1].lower()


def _host(url: str) -> str:
    without_scheme = url.split("://", 1)[-1]
    authority = without_scheme.split("/", 1)[0]
    return authority.rsplit("@", 1)[-1].split(":", 1)[0].lower()


def pytest_configure(config: pytest.Config) -> None:
    if not TEST_DATABASE_URL:
        return

    db_name = _database_name(TEST_DATABASE_URL)
    host = _host(TEST_DATABASE_URL)

    is_local = host in {"localhost", "127.0.0.1", "::1"}
    looks_like_test_db = db_name.startswith("test") or db_name.endswith("_test") or db_name == "test"

    if not (is_local or looks_like_test_db):
        raise pytest.UsageError(
            "Refusing to run DB tests. These tests DROP every table.\n"
            f"  database: {db_name or '(none)'}\n"
            f"  host:     {host}\n"
            "Use a database whose name contains 'test' (e.g. paysplit_test), "
            "or a localhost instance. Do not point this at app data."
        )

    os.environ.pop("DATABASE_URL", None)


@pytest.fixture(scope="session")
def _engine():
    """One engine for the whole run.

    pool_pre_ping replaces a connection the remote server has dropped, which is
    the failure mode behind intermittent timeouts on a hosted database.
    connect_timeout turns a dead route into a fast, legible error instead of a
    10-second hang.
    """
    from sqlalchemy import create_engine

    from paysplit.db.session import normalize_url

    engine = create_engine(
        normalize_url(TEST_DATABASE_URL),
        future=True,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 10},
    )
    yield engine
    engine.dispose()


@pytest.fixture()
def session(_engine):
    """A guaranteed-clean schema per test.

    `drop_all` alone is not enough here, and the failure it leaves is confusing:
    Postgres ENUM types (`kyc_status`, `split_status`, ...) live in the SCHEMA,
    not inside a table. A run that fails part-way can leave the types behind
    while the tables are gone, so the next `create_all` dies with
    "duplicate key value violates unique constraint pg_type_typname_nsp_index".

    Dropping and recreating the schema clears tables AND types in one atomic
    operation, so there is no half-state to inherit. Only ever runs against the
    test database - conftest refuses anything else.
    """
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from paysplit.db.models import Base

    with _engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))

    Base.metadata.create_all(_engine)

    with Session(_engine) as s:
        yield s
        s.rollback()
