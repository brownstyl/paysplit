"""Database engine, pool and session handling.

One engine per process, created lazily on first use. Lazy matters: building the
engine at import time means merely importing a model requires a fully valid
DATABASE_URL, which makes tests and CLI tooling need a database they may not
be touching.

Configuration comes from `config.get_settings()`, which reads the environment
and `.env`. This module has no fallback connection string on purpose — a
missing DATABASE_URL should be a loud startup error, not a silent attempt to
connect to a localhost database that probably isn't running.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from paysplit.config import get_settings


def normalize_url(url: str) -> str:
    """Point a bare Postgres URL at psycopg 3.

    SQLAlchemy maps `postgresql://` to psycopg2, which this project does not
    install. Rewriting it here means a URL copied straight out of the Supabase
    dashboard works instead of failing with "No module named 'psycopg2'".
    """
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def _connect_args(url: str) -> dict:
    """Extra driver options, only where they're needed."""
    args: dict = {}
    if "pooler.supabase.com" in url:
        # Supabase's pooler can hand a connection to a different backend between
        # statements, so prepared statements can outlive their server. psycopg3
        # prepares after a few executions by default; disable that on pooled
        # connections rather than debug a surprise "prepared statement does not
        # exist" under load.
        args["prepare_threshold"] = None
    return args


_engine: Engine | None = None
_sessionmaker: sessionmaker | None = None


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        settings = get_settings()
        url = normalize_url(settings.database_url)

        _engine = create_engine(
            url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=int(os.getenv("DB_POOL_TIMEOUT", "30")),
            # Recycle before the server or a proxy drops an idle connection, and
            # ping before handing one out so a dead connection is replaced
            # instead of raised.
            pool_recycle=300,
            pool_pre_ping=True,
            connect_args=_connect_args(url),
            future=True,
        )

        @event.listens_for(_engine, "connect")
        def _set_session_defaults(dbapi_connection, _record) -> None:
            """Fail loudly rather than hanging on a lock forever."""
            with dbapi_connection.cursor() as cur:
                cur.execute("SET lock_timeout = '5s'")
                cur.execute("SET statement_timeout = '15s'")
                cur.execute("SET idle_in_transaction_session_timeout = '20s'")

    return _engine


def _get_sessionmaker() -> sessionmaker:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = sessionmaker(
            bind=get_engine(),
            autoflush=False,
            expire_on_commit=False,
            class_=Session,
        )
    return _sessionmaker


class Base(DeclarativeBase):
    pass


def new_session() -> Session:
    return _get_sessionmaker()()


@contextmanager
def transaction() -> Iterator[Session]:
    """One transaction per block.

    Commits on clean exit, rolls back on any exception.
    """
    session = new_session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency: a session that is always closed."""
    session = new_session()
    try:
        yield session
    finally:
        session.close()
