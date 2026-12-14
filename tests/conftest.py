"""Shared test configuration.

The DB tests wrap each case in `drop_all` + `create_all`. That is right for a
throwaway database and catastrophic for anything else, so this file refuses to
run them unless the URL's *database name* looks like a test database, or it
points at localhost.

The check is on the parsed database name rather than a substring of the whole
URL: a password or a query parameter containing "test" must not be enough to
talk this into dropping a real database.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_env_file() -> None:
    """Put `.env` into os.environ before the test modules import.

    pytest does not read `.env`, and pydantic-settings only does so when
    `get_settings()` is called - which the DB tests never call. Without this,
    a `TEST_DATABASE_URL` in `.env` is silently invisible and every DB test
    skips. Values already in the real environment win, so a one-off
    `set TEST_DATABASE_URL=...` still overrides the file.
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
        # Only the test URL matters here; loading everything would put secrets
        # in the environment for no reason.
        if key == "TEST_DATABASE_URL" and key not in os.environ:
            os.environ[key] = value


_load_env_file()

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


def _database_name(url: str) -> str:
    """Last path segment, without query or params. Empty if there isn't one."""
    path = url.split("?", 1)[0].rstrip("/")
    # postgresql+psycopg://user:pass@host:port/dbname
    tail = path.rsplit("/", 1)[-1]
    return tail.lower()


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

    # The test modules read TEST_DATABASE_URL; make sure nothing can fall back
    # to DATABASE_URL and aim them somewhere real.
    os.environ.pop("DATABASE_URL", None)
