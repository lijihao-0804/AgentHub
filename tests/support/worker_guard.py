"""Fail closed before the real test worker and its producer can use shared services."""

from __future__ import annotations

import hashlib
import os
import re
import socket
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit


def _require(condition: object) -> None:
    if not condition:
        raise RuntimeError("test resource isolation check failed")


def validate(env: Mapping[str, str], *, settings=None, queue=None, broker=None) -> str:
    """Check explicit locations, independent of dotenv. Never print connection strings."""

    def required(key: str) -> str:
        value = env.get(f"AGENTHUB_{key}")
        _require(isinstance(value, str) and value and value == value.strip())
        return value

    _require(required("TESTING").lower() == "true")
    nonce = required("TEST_ISOLATION_ID")
    _require(re.fullmatch("[0-9a-f]{32}", nonce))
    name = "ah_test_" + nonce
    _require(required("TEST_QUEUE") == name == required("KNOWLEDGE_QDRANT_COLLECTION"))
    folder = Path(required("BLOB_ROOT"))
    _require(folder.is_absolute() and folder.name == name and folder.is_dir())
    _require(folder.resolve() == folder and not folder.is_symlink())
    hosted = (env.get("CI"), env.get("GITHUB_ACTIONS"), env.get("RUNNER_ENVIRONMENT")) == (
        "true",
        "true",
        "github-hosted",
    )
    _require(
        not any(
            k in env
            for k in (
                "CELERY_BROKER_URL",
                "CELERY_BROKER_READ_URL",
                "CELERY_BROKER_WRITE_URL",
                "CELERY_CONFIG_MODULE",
            )
        )
    )
    actual = {}
    ports = set()
    for key, schemes, default, path in (
        (
            "DATABASE_URL",
            ("postgresql+asyncpg", "postgresql"),
            5432,
            "/p0_test_ci" if hosted else "/" + name,
        ),
        ("REDIS_URL", ("redis",), 6379, "/0"),
        ("QDRANT_URL", ("http",), 6333, ""),
    ):
        url = required(key)
        _require(url == required("TEST_" + key))
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            raise RuntimeError("invalid test service address") from None
        _require(parsed.scheme in schemes and not parsed.query and not parsed.fragment)
        _require(parsed.hostname in (("127.0.0.1", "localhost") if hosted else ("127.0.0.1",)))
        _require(port is not None and port not in ports and parsed.path == path)
        _require(port == default if hosted else port > 1024 and port not in (5432, 6333, 6379))
        _require(key == "DATABASE_URL" or parsed.username is None)
        _require(not re.search(r"[\s\\]", url))
        ports.add(port)
        actual[key.lower()] = url
    if settings is not None:
        _require(settings.testing is True and queue == name and broker == actual["redis_url"])
        _require(all(getattr(settings, key, None) == val for key, val in actual.items()))
        _require(
            settings.knowledge_qdrant_collection == name and str(settings.blob_root) == str(folder)
        )
    signature = "\n".join([name, str(folder), *actual.values()])
    return hashlib.sha256(signature.encode()).hexdigest()


def verify_app(app, settings) -> str:
    _require(app.conf.broker_read_url == app.conf.broker_write_url == settings.redis_url)
    return validate(
        os.environ, settings=settings, queue=app.conf.task_default_queue, broker=app.conf.broker_url
    )


def node() -> str:
    return os.environ["AGENTHUB_TEST_QUEUE"] + "@" + socket.gethostname()


def require_worker(app, settings) -> None:
    stamp = verify_app(app, settings)
    receipt = Path(settings.blob_root) / ".worker-ready"
    _require(receipt.is_file() and not receipt.is_symlink())
    _require(receipt.read_text(encoding="ascii") == stamp)
    destination = node()
    replies = app.control.ping(destination=[destination], timeout=7)
    _require(replies == [{destination: {"ok": "pong"}}])
