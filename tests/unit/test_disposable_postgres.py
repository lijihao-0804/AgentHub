"""Offline checks: reject ambiguous DDL destinations before creating an engine."""

from unittest.mock import patch

import pytest
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg

from tests.support.disposable_postgres import loopback_admin_url, private_postgres

LOCAL = "postgresql+asyncpg://tester:synthetic%40%2F%3F@localhost:15432/supplied"
TARGET_ENV = (
    "PGHOST",
    "PGHOSTADDR",
    "PGPORT",
    "PGDATABASE",
    "PGSERVICE",
    "PGSERVICEFILE",
    "PGSYSCONFDIR",
)


@pytest.fixture(autouse=True)
def clean_target_environment(monkeypatch):
    for name in TARGET_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("host", "expected"), [("localhost", "127.0.0.1"), ("127.0.0.1", "127.0.0.1"), ("[::1]", "::1")]
)
def test_admin_and_derived_target_are_direct_loopback(host, expected):
    admin = loopback_admin_url(LOCAL.replace("localhost", host))
    assert admin.drivername == "postgresql+psycopg"
    assert admin.database == "postgres"
    for database in ("postgres", "synthetic_private_db"):
        _, args = PGDialect_psycopg().create_connect_args(admin.set(database=database))
        assert args["host"] == expected
        assert args["port"] == 15432
        assert args["dbname"] == database
        assert args["user"] == "tester"
        assert args["password"] == "synthetic@/?"
        assert "hostaddr" not in args and "service" not in args


def _assert_rejected(url):
    with patch("tests.support.disposable_postgres.create_engine") as create:
        with pytest.raises(ValueError) as exc, private_postgres(url):
            pytest.fail("Unsafe database target accepted")
        assert str(exc.value) == "A direct loopback test connection is required"
        create.assert_not_called()


@pytest.mark.parametrize(
    "query",
    [
        "host=example.invalid",
        "hostaddr=192.0.2.1",
        "dbname=other",
        "port=15433",
        "service=other",
        "sslmode=require",
        "host=",
        "host=localhost&host=other",
        "",
    ],
)
def test_reject_all_query_parameters(query):
    _assert_rejected(f"{LOCAL}?{query}")


@pytest.mark.parametrize("key", TARGET_ENV)
def test_reject_inherited_destination_even_with_explicit_host_and_port(monkeypatch, key):
    monkeypatch.setenv(key, "synthetic")
    _assert_rejected(LOCAL)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql:///postgres",
        "postgresql://example.invalid/postgres",
        "postgresql://127.0.0.1.example.invalid/postgres",
        "postgresql://localhost,example.invalid/postgres",
        "postgresql://[2001:db8::1]/postgres",
        "sqlite://localhost/test",
        "not-a-url-synthetic",
        LOCAL.replace("15432", "synthetic"),
        LOCAL.replace("15432", "0"),
        LOCAL.replace("15432", "65536"),
    ],
)
def test_reject_invalid_or_nonlocal_admin_without_echoing_input(url):
    _assert_rejected(url)


def test_private_database_never_migrates_or_drops_supplied_database():
    with patch("tests.support.disposable_postgres.create_engine") as create:
        engine = create.return_value
        ddl = engine.connect.return_value.__enter__.return_value.exec_driver_sql
        with private_postgres(LOCAL) as target:
            assert create.call_args.args[0].database == "postgres"
            assert target.database.startswith("agenthub_ddl_test_")
            ddl.assert_called_once_with(f'CREATE DATABASE "{target.database}"')
        ddl.assert_called_with(f'DROP DATABASE "{target.database}" WITH (FORCE)')
        assert ddl.call_count == 2
        engine.dispose.assert_called_once_with()
