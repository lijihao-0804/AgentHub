"""IC-03 unit: sandbox destination validation (SSRF / connection / scope / credential)."""

from __future__ import annotations

from types import SimpleNamespace

from packages.evaluation.policy.sandbox import (
    is_forbidden_host,
    resolve_destination,
    validate_destination,
)


def _policy(**overrides):
    base = dict(
        allowed_connection_ids=["conn-1"],
        allowed_resource_scopes=["scope-1"],
        limits={"require_credential": True},
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_forbidden_hosts() -> None:
    for host in (
        "127.0.0.1",
        "10.0.0.5",
        "192.168.1.1",
        "169.254.169.254",
        "localhost",
        "x.internal",
        "::1",
    ):
        assert is_forbidden_host(host), host
    assert not is_forbidden_host("api.example.com")
    assert not is_forbidden_host("8.8.8.8")


def test_resolve_destination_from_server_config_not_agent_args() -> None:
    definition = SimpleNamespace(
        mcp_connection_id="conn-1",
        resource_scope="scope-1",
        credential_ref="cred-9",
    )
    dest = resolve_destination(
        definition,
        {"connection_id": "evil", "credential_ref": "evil", "scope": "evil"},
        server_config={"target_url": "https://api.example.com/v1?x=1"},
    )
    assert dest["target_host"] == "api.example.com"
    assert dest["scope"] == "scope-1" and dest["connection_id"] == "conn-1"
    assert dest["credential_ref"] == "cred-9"


def test_ssrf_target_forbidden() -> None:
    dest = {
        "target_host": "169.254.169.254",
        "scope": "scope-1",
        "connection_id": "conn-1",
        "credential_ref": "c",
    }
    assert "sandbox_target_forbidden" in validate_destination(dest, _policy())


def test_connection_and_scope_violations() -> None:
    dest = {"connection_id": "conn-x", "scope": "scope-x", "credential_ref": "c"}
    violations = validate_destination(dest, _policy())
    assert "sandbox_connection_not_allowed" in violations
    assert "sandbox_scope_not_allowed" in violations


def test_credential_missing() -> None:
    dest = {"connection_id": "conn-1", "scope": "scope-1"}
    assert "sandbox_credential_missing" in validate_destination(dest, _policy())


def test_clean_destination_passes() -> None:
    dest = {
        "target_host": "api.example.com",
        "connection_id": "conn-1",
        "scope": "scope-1",
        "credential_ref": "c",
    }
    assert validate_destination(dest, _policy()) == []
