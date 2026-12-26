"""Ordinary launcher only. No processes, network, credentials or wall-clock waits."""

import subprocess
from types import SimpleNamespace

import httpx
import pytest

from scripts import local_dev

HEALTHY = {
    "postgres": "healthy",
    "redis": "healthy",
    "qdrant": "healthy",
    "worker": "healthy",
    "queue": "healthy",
    "backlog": "empty",
    "broker_delivery": "clear",
    "langfuse": "disabled",
}


@pytest.fixture
def probes(monkeypatch):
    state = SimpleNamespace(
        now=0,
        calls=0,
        pings=0,
        deps=[HEALTHY],
        pong=[0],
        proxy={"service": "agenthub-api", "status": "ok"},
    )

    def advance(seconds):
        state.now += seconds

    def respond(request):
        assert request.url.host == "127.0.0.1" and request.method == "GET"
        if request.url.path == "/api/v1/dependencies":
            assert request.url.port == 8000
            deps = state.deps[min(state.calls, len(state.deps) - 1)]
            state.calls += 1
            if isinstance(deps, int):
                return httpx.Response(deps, content=b"invalid")
            return httpx.Response(200, json={"dependencies": deps})
        assert request.url.port == 3000
        if request.url.path == "/login":
            return httpx.Response(200)
        assert request.url.path == "/api/v1/health"
        return httpx.Response(200, json=state.proxy)

    def ping(args, **kwargs):
        assert args[-2:] == ["--ping", "owned-worker"]
        result = state.pong[min(state.pings, len(state.pong) - 1)]
        state.pings += 1
        if isinstance(result, Exception):
            raise result
        advance(state.ping_delay)
        return SimpleNamespace(returncode=result)

    client = httpx.Client(transport=httpx.MockTransport(respond), trust_env=False)
    state.ping_delay = 0
    monkeypatch.setattr(local_dev.httpx, "Client", lambda **_: client)
    monkeypatch.setattr(local_dev.subprocess, "run", ping)
    monkeypatch.setattr(
        local_dev, "time", SimpleNamespace(monotonic=lambda: state.now, sleep=advance)
    )
    return state


@pytest.mark.parametrize(
    "key,value",
    [
        ("postgres", "degraded"),
        ("redis", "disabled"),
        ("qdrant", "degraded"),
        ("queue", "degraded"),
        ("worker", "unknown"),
        ("worker", "degraded"),
        ("backlog", "pending"),
        ("backlog", "unknown"),
        ("broker_delivery", "reconcile_required"),
        ("broker_delivery", "inconsistent"),
        ("broker_delivery", "unknown"),
        ("broker_delivery", ["clear"]),
    ],
)
def test_incomplete_dependencies_block_startup_even_with_pong(probes, key, value):
    probes.deps = [{**HEALTHY, key: value}]
    with pytest.raises(RuntimeError, match=key):
        local_dev.wait_ready({}, "owned-worker", timeout=1)
    assert probes.calls == 2


@pytest.mark.parametrize("payload", [None, [], {}, 404, 200, 503])
def test_unavailable_or_malformed_probe_is_not_ready(probes, payload):
    probes.deps = [payload]
    with pytest.raises(RuntimeError, match="API dependencies"):
        local_dev.wait_ready({}, "owned-worker", timeout=1)


@pytest.mark.parametrize("key", ["worker", "queue", "backlog", "broker_delivery"])
def test_missing_observation_is_not_ready(probes, key):
    probes.deps = [{k: v for k, v in HEALTHY.items() if k != key}]
    with pytest.raises(RuntimeError, match=key):
        local_dev.wait_ready({}, "owned-worker", timeout=1)


@pytest.mark.parametrize("delivery", ["clear", "in_flight"])
def test_recheck_all_after_failure(probes, delivery):
    probes.deps = [
        HEALTHY,
        {**HEALTHY, "queue": "degraded"},
        {**HEALTHY, "broker_delivery": delivery},
    ]
    probes.pong = [subprocess.TimeoutExpired("probe", 1), 0]
    local_dev.wait_ready({}, "owned-worker", timeout=2)
    assert (probes.calls, probes.pings) == (3, 2)


def test_previous_api_success_does_not_mask_lost_worker(probes):
    probes.deps = [HEALTHY, {**HEALTHY, "worker": "degraded"}]
    probes.pong = [1, 0]
    with pytest.raises(RuntimeError, match="API dependencies"):
        local_dev.wait_ready({}, "owned-worker", timeout=1)


def test_proxy_identity_is_not_a_health_verdict(probes):
    probes.proxy["status"] = "failed"
    with pytest.raises(RuntimeError, match="Web API proxy"):
        local_dev.wait_ready({}, "owned-worker", timeout=1)


@pytest.mark.parametrize("result", [1, OSError(), subprocess.TimeoutExpired("probe", 1)])
def test_queue_heartbeat_cannot_replace_own_worker_ping(probes, result):
    probes.pong = [result]
    with pytest.raises(RuntimeError, match="worker"):
        local_dev.wait_ready({}, "owned-worker", timeout=1)
    assert probes.pings == 2


def test_late_pong_cannot_reopen_startup_deadline(probes):
    probes.ping_delay = 2
    with pytest.raises(RuntimeError, match="deadline"):
        local_dev.wait_ready({}, "owned-worker", timeout=1)
