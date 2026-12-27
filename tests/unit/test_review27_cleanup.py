"""Exercise cleanup with a synthetic disposable service, without contacting Docker."""
from subprocess import CalledProcessError, TimeoutExpired
from unittest.mock import Mock, call

import pytest

from tests.support import isolated


def test_stop_retries_only_the_same_container(monkeypatch):
    name = "a" * 64
    transient = CalledProcessError(1, ["docker"])
    docker = Mock(side_effect=[transient, name, name])
    monkeypatch.setattr(isolated, "docker", docker)
    monkeypatch.setattr(isolated.time, "sleep", Mock())
    isolated._stop_owned(name)
    assert docker.call_args_list == [
        call("stop", "--timeout", "10", name),
        call("ps", "--all", "--no-trunc", "--filter", f"id={name}", "--format", "{{.ID}}"),
        call("stop", "--timeout", "10", name),
    ]


def test_stop_verifies_ambiguous_result_and_keeps_errors(monkeypatch):
    timeout = TimeoutExpired(["docker"], 1)
    docker = Mock(side_effect=[timeout, "", timeout, "b" * 64])
    monkeypatch.setattr(isolated, "docker", docker)
    isolated._stop_owned("a" * 64)
    with pytest.raises(TimeoutExpired):
        isolated._stop_owned("a" * 64)
    with pytest.raises(RuntimeError):
        isolated._stop_owned("ah_test_not_an_id")
    assert docker.call_count == 4
