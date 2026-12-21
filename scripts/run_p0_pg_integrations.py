"""Run the P0 regression suites locally with python -m scripts.run_p0_pg_integrations."""

import os
import subprocess
import sys
import time
from contextlib import contextmanager
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config

SUITES = [
    "tests/integration/test_approval_reconcile.py",
    "tests/integration/test_enhancement3a_mcp_connections.py",
    "tests/integration/test_enhancement3bc_mcp_import.py",
    "tests/integration/test_enhancement3bc_mcp_read_runtime.py",
    "tests/integration/test_enhancement3bc_mcp_write_approval.py",
    "tests/integration/test_m4a_publish.py",
    "tests/integration/test_eval07_runner.py",
    "tests/unit/test_api_receipt_connectors.py",
    "tests/unit/test_mcp_write_strategy.py",
    "tests/unit/test_ce01_runtime_config.py",
    "tests/unit/test_eval07_runner.py",
]


@contextmanager
def disposable_pg():
    host = (
        "npipe:////./pipe/dockerDesktopLinuxEngine"
        if sys.platform == "win32"
        else "unix:///var/run/docker.sock"
    )

    def docker(*args):
        return subprocess.check_output(["docker", "--host", host, *args], text=True).strip()

    name = f"p0_test_{uuid4().hex}"
    password = uuid4().hex
    container = docker(
        "run",
        "--pull=never",
        "--rm",
        "-d",
        "--tmpfs",
        "/var/lib/postgresql/data",
        "-p",
        "127.0.0.1::5432",
        "-e",
        f"POSTGRES_DB={name}",
        "-e",
        f"POSTGRES_PASSWORD={password}",
        "postgres:16-alpine",
    )
    try:
        address, port = docker("port", container, "5432/tcp").split(":")
        if address != "127.0.0.1" or not 1024 <= int(port) <= 65535 or int(port) == 5432:
            raise RuntimeError("Expected a dedicated loopback port")
        for _ in range(100):
            try:
                docker("exec", container, "pg_isready", "-h", address, "-U", "postgres", "-d", name)
                break
            except subprocess.CalledProcessError:
                time.sleep(0.2)
        else:
            raise RuntimeError("Disposable PostgreSQL did not start")
        yield f"postgresql+asyncpg://postgres:{password}@{address}:{port}/{name}"
    finally:
        docker("stop", "-t", "2", container)


def main():
    # This process is dedicated to pytest. Keep local secrets and DB overrides out.
    for key in list(os.environ):
        if key.startswith(("AGENTHUB_", "DOCKER_", "PG", "PYTEST_")):
            del os.environ[key]
    with disposable_pg() as url:
        os.environ.update(
            AGENTHUB_DATABASE_URL=url,
            AGENTHUB_TEST_DATABASE_URL=url,
            AGENTHUB_TESTING="true",
            AGENTHUB_ENVIRONMENT="test",
            AGENTHUB_EVAL07_DOCKER="1",
        )
        from packages.core.config.settings import Settings, get_settings
        from scripts.bootstrap_checkpoint import bootstrap

        Settings.model_config["env_file"] = None
        get_settings.cache_clear()
        if get_settings().database_url != url:
            raise RuntimeError("Refusing to migrate a different database")
        command.upgrade(Config("alembic.ini"), "head")
        bootstrap(url)
        # EVAL-07 owns its own independent Docker fixture and migration.
        return pytest.main(
            ["-o", "addopts=", "-ra", "--tb=short", "-p", "no:cacheprovider", *SUITES]
        )


if __name__ == "__main__":
    sys.exit(main())
