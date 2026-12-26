from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from tests.support.worker_guard import validate

_ID = "0123456789abcdef" * 2
_NAME = f"ah_test_{_ID}"
_OTHER = "ah_test_" + "f" * 32
_PASSWORD = "synthetic_pw_9X"
_URLS = {
    "DATABASE_URL": f"postgresql+asyncpg://test:{_PASSWORD}@127.0.0.1:50111/{_NAME}",
    "REDIS_URL": "redis://127.0.0.1:50112/0",
    "QDRANT_URL": "http://127.0.0.1:50113",
}
_BASE = {
    "TESTING": "true",
    "TEST_ISOLATION_ID": _ID,
    "TEST_QUEUE": _NAME,
    "KNOWLEDGE_QDRANT_COLLECTION": _NAME,
    **_URLS,
    **{f"TEST_{key}": value for key, value in _URLS.items()},
}


@pytest.fixture
def env(tmp_path):
    blob = tmp_path.resolve() / _NAME
    blob.mkdir()
    return {f"AGENTHUB_{key}": value for key, value in {**_BASE, "BLOB_ROOT": str(blob)}.items()}


def _worker(env):
    return {
        "settings": SimpleNamespace(
            testing=True,
            database_url=env["AGENTHUB_DATABASE_URL"],
            redis_url=env["AGENTHUB_REDIS_URL"],
            qdrant_url=env["AGENTHUB_QDRANT_URL"],
            knowledge_qdrant_collection=env["AGENTHUB_KNOWLEDGE_QDRANT_COLLECTION"],
            blob_root=env["AGENTHUB_BLOB_ROOT"],
        ),
        "queue": env["AGENTHUB_TEST_QUEUE"],
        "broker": env["AGENTHUB_REDIS_URL"],
    }


def _reject(env, **actual):
    with pytest.raises(RuntimeError) as error:
        validate(env, **actual)
    assert _PASSWORD not in str(error.value)
    assert _PASSWORD not in repr(error.value)


def test_launcher_and_worker_share_stable_redacted_digest(env):
    digest = validate(env)
    assert isinstance(digest, str) and digest.strip()
    assert _PASSWORD not in digest
    assert digest == validate(dict(reversed(env.items())))
    assert digest == validate(env, **_worker(env))


@pytest.mark.parametrize("key", [*_BASE, "BLOB_ROOT"])
def test_each_explicit_setting_is_required(env, key):
    env.pop(f"AGENTHUB_{key}")
    _reject(env)


@pytest.mark.parametrize("key", _URLS)
@pytest.mark.parametrize("prefix", ["AGENTHUB_", "AGENTHUB_TEST_"])
def test_endpoint_pair_must_match(env, key, prefix):
    env[prefix + key] = _URLS[key].replace(":5011", ":5021")
    _reject(env)


@pytest.mark.parametrize(
    ("key", "port"),
    [("DATABASE_URL", 5432), ("REDIS_URL", 6379), ("QDRANT_URL", 6333)],
)
@pytest.mark.parametrize("alias", [False, True], ids=["default-port", "localhost"])
def test_matching_urls_still_require_explicit_loopback_and_isolated_port(env, key, port, alias):
    url = _URLS[key]
    if alias:
        url = url.replace("127.0.0.1", "localhost")
    else:
        url = url.replace(f":{urlsplit(url).port}", f":{port}")
    env["AGENTHUB_" + key] = env["AGENTHUB_TEST_" + key] = url
    _reject(env)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TESTING", "false"),
        ("TEST_ISOLATION_ID", _ID[:-1]),
        ("TEST_ISOLATION_ID", "g" * 32),
        ("TEST_QUEUE", "celery"),
        ("TEST_QUEUE", _OTHER),
        ("KNOWLEDGE_QDRANT_COLLECTION", "agenthub_knowledge"),
        ("KNOWLEDGE_QDRANT_COLLECTION", _OTHER),
        ("BLOB_ROOT", "data/blobs"),
        ("BLOB_ROOT", _NAME),
    ],
)
def test_reject_defaults_and_wrong_identity(env, key, value):
    env["AGENTHUB_" + key] = value
    _reject(env)


def test_database_name_is_bound_to_isolation_id(env):
    url = _URLS["DATABASE_URL"].replace(_NAME, _OTHER)
    env["AGENTHUB_DATABASE_URL"] = env["AGENTHUB_TEST_DATABASE_URL"] = url
    _reject(env)


@pytest.mark.parametrize("invalid_id", [_ID[:-1], "g" * 32])
def test_invalid_id_is_rejected_even_if_all_names_agree(env, invalid_id):
    blob = Path(env["AGENTHUB_BLOB_ROOT"])
    blob.rename(blob.with_name(f"ah_test_{invalid_id}"))
    _reject({key: value.replace(_ID, invalid_id) for key, value in env.items()})


def test_blob_root_must_exist_and_belong_to_this_run(env):
    blob = Path(env["AGENTHUB_BLOB_ROOT"])
    other = blob.rename(blob.with_name(_OTHER))
    _reject(env)
    assert not blob.exists()
    env["AGENTHUB_BLOB_ROOT"] = str(other)
    _reject(env)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("testing", False),
        ("database_url", _URLS["DATABASE_URL"].replace("50111", "50121")),
        ("redis_url", _URLS["REDIS_URL"].replace("50112", "50122")),
        ("qdrant_url", _URLS["QDRANT_URL"].replace("50113", "50123")),
        ("knowledge_qdrant_collection", _OTHER),
        ("blob_root", "data/blobs"),
        ("queue", "celery"),
        ("broker", _URLS["REDIS_URL"].replace("/0", "/1")),
        ("queue", None),
        ("broker", None),
    ],
)
def test_worker_effective_configuration_must_match(env, field, value):
    actual = _worker(env)
    if field in {"queue", "broker"}:
        actual[field] = value
    else:
        setattr(actual["settings"], field, value)
    _reject(env, **actual)


def test_bad_effective_worker_cannot_signal_readiness_or_be_contacted(env, monkeypatch):
    from tests.support.worker_guard import require_worker

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    actual = _worker(env)
    settings = actual["settings"]
    app = SimpleNamespace(
        conf=SimpleNamespace(
            broker_read_url=settings.redis_url,
            broker_write_url=settings.redis_url,
            broker_url=settings.redis_url,
            task_default_queue=actual["queue"],
        ),
        control=SimpleNamespace(ping=lambda **kw: pytest.fail("unexpected broker access")),
    )
    folder = Path(env["AGENTHUB_BLOB_ROOT"])
    (folder / ".worker-ready").write_text("wrong instance")
    with pytest.raises(RuntimeError):
        require_worker(app, settings)
    monkeypatch.delenv("AGENTHUB_QDRANT_URL")
    with pytest.raises(RuntimeError):
        require_worker(app, settings)


def test_hosted_exception_requires_all_three_markers(env):
    for name, url in {
        "DATABASE_URL": "postgresql+asyncpg://fixture@127.0.0.1:5432/p0_test_ci",
        "QDRANT_URL": "http://localhost:6333",
        "REDIS_URL": "redis://127.0.0.1:6379/0",
    }.items():
        env["AGENTHUB_" + name] = env["AGENTHUB_TEST_" + name] = url
    env.update(CI="true", GITHUB_ACTIONS="true", RUNNER_ENVIRONMENT="github-hosted")
    assert validate(env)
    for marker in ("CI", "GITHUB_ACTIONS", "RUNNER_ENVIRONMENT"):
        _reject({k: v for k, v in env.items() if k != marker})
