"""Run selected integration tests on three disposable Docker services and a private worker.

Usage: python -m tests.support.isolated tests/integration/test_m3b_worker.py
Only local images, dynamic loopback ports and private temporary storage are used.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

from tests.support.worker_guard import validate

ROOT = Path(__file__).resolve().parents[2]


def docker(*args, extra=None):
    response = subprocess.run(
        ["docker", *args],
        env={**os.environ, **(extra or {})},
        capture_output=True,
        timeout=75,
        check=True,
    )
    return response.stdout.decode().strip()


@contextmanager
def container(name, service, image, port, data, *, variables=None, flags=()):
    values = variables or {}
    ident = docker(
        "run",
        "--rm",
        "--pull=never",
        "-d",
        "--name",
        name + "_" + service,
        "--publish",
        f"127.0.0.1::{port}",
        "--tmpfs",
        data + ":rw,size=512m",
        *(x for key in values for x in ("-e", key)),
        image,
        *flags,
        extra=values,
    )
    if not re.fullmatch("[a-f0-9]{64}", ident):
        raise RuntimeError("unverified container id")
    try:
        endpoint = docker("port", ident, f"{port}/tcp")
        if not re.fullmatch(r"127\.0\.0\.1:\d+", endpoint):
            raise RuntimeError("not a private loopback port")
        yield endpoint
    finally:
        _stop_owned(ident)


def _stop_owned(ident: str) -> None:
    """Allow for a slow Docker desktop daemon, never target a reusable name."""
    if not re.fullmatch("[a-f0-9]{64}", ident):
        raise RuntimeError("unverified container id")
    for attempt in range(3):
        try:
            docker("stop", "--timeout", "10", ident)
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            # --rm can finish after a client-side timeout. Only an exact
            # daemon readback can turn an ambiguous stop into success.
            rows = docker(
                "ps", "--all", "--no-trunc", "--filter", f"id={ident}", "--format", "{{.ID}}"
            ).splitlines()
            if not rows:
                return
            if rows != [ident] or attempt == 2:
                raise
            time.sleep(1 + attempt)


@contextmanager
def resources():
    if os.environ.get("DOCKER_HOST") or docker(
        "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    ) not in {
        "npipe:////./pipe/dockerDesktopLinuxEngine",
        "npipe:////./pipe/docker_engine",
        "unix:///var/run/docker.sock",
    }:
        raise RuntimeError("local Docker context required")
    key = secrets.token_hex(16)
    name = "ah_test_" + key
    password = secrets.token_hex(24)
    with (
        tempfile.TemporaryDirectory() as root,
        container(
            name,
            "db",
            "postgres:16-alpine",
            5432,
            "/var/lib/postgresql/data",
            variables={
                "POSTGRES_DB": name,
                "POSTGRES_PASSWORD": password,
                "POSTGRES_USER": "fixture",
            },
        ) as db,
        container(
            name,
            "cache",
            "redis:7-alpine",
            6379,
            "/data",
            flags=("redis-server", "--save", "", "--appendonly", "no"),
        ) as redis,
        container(
            name,
            "vectors",
            "qdrant/qdrant:v1.13.6",
            6333,
            "/qdrant/storage",
            variables={"QDRANT__TELEMETRY_DISABLED": "true"},
        ) as vectors,
    ):
        folder = Path(root).resolve() / name
        folder.mkdir()
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().startswith(("AGENTHUB_", "CELERY_", "OTEL_", "POSTGRES_", "PYTEST_"))
            and k not in {"GITHUB_ACTIONS", "RUNNER_ENVIRONMENT"}
        }
        env.update(
            AGENTHUB_TESTING="true",
            AGENTHUB_TEST_ISOLATION_ID=key,
            # Never inherit a developer's disposable quota port. The only
            # allowed target for these opt-in tests is this run's loopback.
            PLAT04_DISPOSABLE_REDIS_PORT=redis.rsplit(":", 1)[1],
            AGENTHUB_AE6B_REDIS_URL=f"redis://{redis}/3",
            AGENTHUB_G4_TEST_REDIS_URL=f"redis://{redis}/4",
            AGENTHUB_TEST_QUEUE=name,
            AGENTHUB_KNOWLEDGE_QDRANT_COLLECTION=name,
            AGENTHUB_BLOB_ROOT=str(folder),
            NO_PROXY="127.0.0.1,localhost",
            no_proxy="127.0.0.1,localhost",
        )
        for suffix, url in {
            "DATABASE_URL": f"postgresql+asyncpg://fixture:{password}@{db}/{name}",
            "REDIS_URL": f"redis://{redis}/0",
            "QDRANT_URL": f"http://{vectors}",
        }.items():
            env["AGENTHUB_" + suffix] = env["AGENTHUB_TEST_" + suffix] = url
        stamp = validate(env)
        print("Isolated launcher", stamp[:12], flush=True)
        yield env


def command(module, *args):
    return [sys.executable, "-B", "-X", "utf8", "-m", module, *args]


def check_services(env):
    import psycopg
    from redis import Redis
    from redis.exceptions import RedisError

    with (
        httpx.Client(trust_env=False, timeout=2) as http,
        Redis.from_url(env["AGENTHUB_REDIS_URL"], socket_timeout=2) as cache,
    ):
        for _ in range(60):
            try:
                with psycopg.connect(
                    env["AGENTHUB_DATABASE_URL"].replace("+asyncpg", ""), connect_timeout=2
                ):
                    if cache.ping() and http.get(env["AGENTHUB_QDRANT_URL"] + "/readyz").is_success:
                        return
            except (httpx.HTTPError, psycopg.Error, RedisError):
                pass
            time.sleep(0.5)
    raise RuntimeError("disposable service not ready")


def run(env, module, *args):
    result = subprocess.run(
        command(module, *args), env=env, cwd=ROOT, capture_output=True, timeout=720
    )
    raw = (result.stdout + result.stderr).decode("utf8", "replace")
    clean = re.sub(r"postgres(?:ql)?[^\s]*://\S+", "<disposable-db>", raw)
    if result.returncode:
        print(clean[-9000:], flush=True)
        raise SystemExit(result.returncode)
    print(module, clean[-400:] if module == "pytest" else "ok", flush=True)


def main(files):
    if not files or any(
        not re.fullmatch(r"tests/integration/test_[\w]+\.py", f) or not (ROOT / f).is_file()
        for f in files
    ):
        raise SystemExit("supply explicit integration test files")
    with resources() as env:
        check_services(env)
        run(env, "alembic", "upgrade", "head")
        run(env, "alembic", "check")
        run(env, "tests.support.isolated", "--bootstrap-local")
        worker = subprocess.Popen(
            command("tests.support.celery_worker"),
            env=env,
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            receipt = Path(env["AGENTHUB_BLOB_ROOT"]) / ".worker-ready"
            for _ in range(100):
                if worker.poll() is not None:
                    raise RuntimeError("private worker refused startup")
                if receipt.is_file() and receipt.read_text(encoding="ascii") == validate(env):
                    break
                time.sleep(0.3)
            else:
                raise RuntimeError("no matching worker resource receipt")
            run(env, "tests.support.isolated", "--ready-local")
            run(
                env,
                "pytest",
                "-o",
                "addopts=",
                "-q",
                "--tb=short",
                "-rs",
                "--disable-warnings",
                *files,
            )
        finally:
            if worker.poll() is None:
                worker.terminate()
            worker.wait(timeout=20)


if __name__ == "__main__":
    if sys.argv[1:] == ["--bootstrap-local"]:
        validate(os.environ)
        from scripts.bootstrap_checkpoint import bootstrap

        bootstrap(os.environ["AGENTHUB_TEST_DATABASE_URL"])
    elif sys.argv[1:] == ["--ready-local"]:
        validate(os.environ)
        from apps.worker.celery_app import celery_app
        from packages.core.config.settings import get_settings
        from tests.support.worker_guard import require_worker

        for _ in range(4):
            try:
                require_worker(celery_app, get_settings())
                break
            except RuntimeError:
                time.sleep(0.5)
        else:
            raise RuntimeError("no live worker on private queue")
    else:
        main(sys.argv[1:])
