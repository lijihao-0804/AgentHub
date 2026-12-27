"""Local-only E52 metrology and resource guards."""

import pytest

from scripts import night_runtime as runtime


def test_e52_percentile_uses_round_index():
    # 60 dense events -> index round(.95 * 59) = 56.
    data = runtime.stats(list(reversed(range(60))))
    assert data["p95"] == 56
    assert data["p50"] == 30
    assert data["n"] == 60
    assert runtime.stats([])["p95"] is None


def test_yield_before_arecord_return_still_counts():
    result = runtime.timings({1: 1, 2: 4}, {1: 3, 2: 5}, {1: 2, 2: 6})
    assert result["e52"]["ms"] == [1000]
    assert result["record_to_yield"]["ms"] == [1000, 2000]


@pytest.mark.parametrize("arrivals", [{1: 2}, {2: 3, 1: 4}, {1: 2, 3: 4}])
def test_sequence_failure_invalidates_trial(arrivals):
    with pytest.raises(RuntimeError, match="Sequence mismatch"):
        runtime.timings({1: 1, 2: 2}, {1: 2, 2: 3}, arrivals)


def test_non_local_context_never_starts_containers(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)

    def docker(*args):
        assert args[0] == "context"
        return "ssh://example.invalid"

    monkeypatch.setattr(runtime, "docker", docker)
    with pytest.raises(RuntimeError, match="Local Docker"), runtime.isolated():
        pytest.fail("Must not start")


def test_startup_failure_only_removes_owned_container(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    removed = []

    def docker(command, *args):
        if command == "context":
            return "unix:///var/run/docker.sock"
        if command == "run":
            assert "--pull=never" in args and "127.0.0.1::5432" in args
            return "this-instance"
        if command == "inspect":
            raise TimeoutError
        assert command == "rm"
        removed.append(args)

    monkeypatch.setattr(runtime, "docker", docker)
    with pytest.raises(TimeoutError), runtime.isolated():
        pytest.fail("Must not yield")
    assert removed == [("-f", "this-instance")]
