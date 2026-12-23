"""Own the lifetime of one fresh loopback database for integration DDL."""

import os
from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

# PGHOSTADDR can change the actual connection even with an explicit host.
# Service profiles can supply additional connection parameters behind the URL.
_LIBPQ_TARGET_ENV = (
    "PGHOST",
    "PGHOSTADDR",
    "PGPORT",
    "PGDATABASE",
    "PGSERVICE",
    "PGSERVICEFILE",
    "PGSYSCONFDIR",
)


def loopback_admin_url(url: str) -> URL:
    """Validate before creating any engine, including for retained test databases."""
    error = "A direct loopback test connection is required"
    if any(os.environ.get(key) for key in _LIBPQ_TARGET_ENV):
        raise ValueError(error)
    # SQLAlchemy drops blank query values. Reject the raw delimiter too.
    if not isinstance(url, str) or "?" in url:
        raise ValueError(error)
    try:
        admin = make_url(url)
    except (ArgumentError, ValueError):
        raise ValueError(error) from None
    if (
        admin.drivername
        not in {"postgresql", "postgresql+asyncpg", "postgresql+psycopg", "postgresql+psycopg2"}
        or admin.host not in {"localhost", "127.0.0.1", "::1"}
        or admin.query
        or (admin.port is not None and not 1 <= admin.port <= 65535)
    ):
        raise ValueError(error)
    return admin.set(
        drivername="postgresql+psycopg",
        host="127.0.0.1" if admin.host == "localhost" else admin.host,
        database="postgres",
    )


@contextmanager
def private_postgres(url: str):
    admin = loopback_admin_url(url)
    name = "agenthub_ddl_test_" + uuid4().hex
    server = create_engine(admin, isolation_level="AUTOCOMMIT")
    try:
        with server.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
        try:
            yield admin.set(database=name)
        finally:
            with server.connect() as conn:
                conn.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')
    finally:
        server.dispose()
