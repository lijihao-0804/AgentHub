"""Own the lifetime of one fresh loopback database for integration DDL."""

from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url


@contextmanager
def private_postgres(url: str):
    admin = make_url(url).set(drivername="postgresql+psycopg", database="postgres")
    if admin.host not in {"localhost", "127.0.0.1", "::1"} or admin.query:
        raise ValueError("A direct loopback test connection is required")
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
