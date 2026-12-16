"""Database access: engine, sessions and the transaction helper.

DATABASE_URL uses the psycopg 3 driver, for example
    postgresql+psycopg://tickets:tickets@postgres:5432/tickets

The engine is created lazily, so tests can point DATABASE_URL at the test
database before anything touches it.
"""

import os
from contextlib import contextmanager
from functools import lru_cache
from typing import Iterator

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

DEFAULT_URL = "postgresql+psycopg://tickets:tickets@localhost:5432/tickets"


def database_url() -> str:
    return os.environ.get("DATABASE_URL", DEFAULT_URL)


@lru_cache(maxsize=None)
def get_engine() -> Engine:
    return create_engine(
        database_url(),
        pool_pre_ping=True,
        pool_size=int(os.environ.get("DB_POOL_SIZE", "10")),
        max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "20")),
        # Timestamps come back in UTC whatever the server's default zone is.
        connect_args={"options": "-c timezone=UTC"},
    )


@lru_cache(maxsize=None)
def _session_factory() -> sessionmaker:
    return sessionmaker(get_engine(), expire_on_commit=False)


@contextmanager
def transaction() -> Iterator[Session]:
    """One session, one transaction: commit on success, roll back on any exception
    (including ApiError, so a rejected request never leaves partial writes)."""
    session: Session = _session_factory()()
    try:
        with session.begin():
            yield session
    finally:
        session.close()
