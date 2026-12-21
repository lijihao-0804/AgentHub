from __future__ import annotations

from unittest.mock import Mock

import pytest

from packages.control_plane.audit import UnsafeAuditMetadata, append_audit, assert_safe_metadata
from packages.observability.safe import _safe_attributes


def test_trace_attributes_redact_secret_shaped_values() -> None:
    safe = _safe_attributes(
        {
            "message": "contact alice@example.com or +86 138 0013 8000",
            "provider_error": "Bearer abcdefghijklmnop sk-proj-1234567890",
            "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.signature12345",
        }
    )

    rendered = " ".join(str(value) for value in safe.values())
    assert "alice@example.com" not in rendered
    assert "138 0013 8000" not in rendered
    assert "sk-proj-1234567890" not in rendered
    assert "abcdefghijklmnop" not in rendered
    assert "eyJhbGciOiJIUzI1NiJ9" not in rendered


def test_audit_metadata_redacts_values_and_still_rejects_secret_keys() -> None:
    sanitized = assert_safe_metadata({"detail": "reach alice@example.com"})
    assert sanitized["detail"] == "reach [REDACTED_EMAIL]"

    try:
        assert_safe_metadata({"refresh_token": "never store"})
    except UnsafeAuditMetadata:
        pass
    else:
        raise AssertionError("secret-like audit keys must remain rejected")


def test_append_audit_omits_dynamic_keys_without_collisions_or_losing_safe_fields():
    session = Mock()
    nested = {
        "alice@example.com": "first private value",
        "bob@example.com": "second private value",
        "[REDACTED_EMAIL]": "literal",
        "+1 202 555 0147": "private",
        "sk-proj-123456789012": "private",
        "Bearer abcdefghijklmnop": "private",
        "eyJabc.payload.signature": "private",
    }
    entry = append_audit(
        session,
        action="approval.decide",
        resource_type="approval",
        request_id=None,
        safe_metadata={"decision": "APPROVED", "details": ([nested],), "a@b.example": "private"},
    )
    session.add.assert_called_once_with(entry)
    assert entry.safe_metadata == {
        "decision": "APPROVED",
        "details": ([{"[REDACTED_EMAIL]": "literal"}],),
    }
    assert len(nested) == 7


@pytest.mark.parametrize("key", ["api_key", "privateKey", "authorization", "cookie", "token"])
def test_append_audit_rejects_named_secrets_before_persistence(key):
    session = Mock()
    with pytest.raises(UnsafeAuditMetadata, match="forbidden audit metadata key"):
        append_audit(
            session,
            action="test",
            resource_type="test",
            request_id=None,
            safe_metadata={"outer": [{key: "short"}]},
        )
    session.add.assert_not_called()


def test_tool_audit_argument_names_stay_values():
    from packages.tools.audit import ToolAudit

    names = ("token", "query", "a@b.example", "unknown_field", "limit")
    metadata = ToolAudit("search", None, "v1", None, "ok", None, 1.5, names).metadata()
    safe = assert_safe_metadata(metadata, resource_type="tool")
    for projection in (metadata, safe):
        assert projection["argument_keys"] == ["limit", "query"]
        for excluded in ("a@b.example", "token", "unknown_field"):
            assert excluded not in repr(projection)
    assert safe["duration_ms"] == 1.5


def test_trace_attributes_redact_nested_values_and_secret_shaped_keys() -> None:
    safe = _safe_attributes(
        {
            "details": {
                "email": "nested@example.com",
                "phone": "+1 202 555 0147",
                "api_key": "sk-proj-nested-secret",
                "items": [
                    {"token": "Bearer nested-token-value"},
                    "contact nested@example.com",
                ],
            }
        }
    )

    assert "api_key" not in safe["details"]
    assert "token" not in safe["details"]["items"][0]
    assert "nested@example.com" not in str(safe)
    assert "202 555 0147" not in str(safe)


def test_audit_and_trace_preserve_iso_time_but_redact_actual_phone_numbers():
    stamp = "2026-12-21T12:34:56.123456+00:00"
    for check in (assert_safe_metadata, _safe_attributes):
        safe = check({"at": stamp, "summary": f"{stamp} +1 202 555 0199"})
        assert safe["at"] == stamp
        assert safe["summary"] == f"{stamp} [REDACTED_PHONE]"


def test_dynamic_trace_keys_cannot_leak_values():
    safe = _safe_attributes(
        {
            "alice@example.com": "private",
            "privateKey": "private",
            "details": {"sk-proj-1234567890123": "private", "accessToken": "private", "ok": 1},
        }
    )
    assert safe == {"details": {"ok": 1}}


def test_untrusted_object_never_stringified_as_trace_key():
    class Unsafe:
        def __str__(self):
            raise AssertionError("must not stringify")

    assert _safe_attributes({Unsafe(): "no", "nested": {Unsafe(): "no"}}) == {"nested": {}}


def test_trace_key_separators_do_not_expose_short_credentials():
    assert _safe_attributes(
        {"API Key": "private", "details": {"access.token": "private", "token_count": 2}}
    ) == {"details": {"token_count": 2}}


def test_tool_audit_only_preserves_canonical_ids_in_declared_fields():
    revision = "856fedac-027d-46c6-8fef-123456789012"
    event = append_audit(
        Mock(),
        action="tool.execute",
        resource_type="tool",
        request_id=None,
        safe_metadata={
            "tool_revision_id": revision,
            "agent_version_id": "+1 202 555 0199",
            "details": f"contact {revision}",
            "nested": {"tool_revision_id": revision},
        },
    )
    assert event.safe_metadata["tool_revision_id"] == revision
    assert event.safe_metadata["agent_version_id"] == "[REDACTED_PHONE]"
    assert "123456789012" not in event.safe_metadata["details"]
    assert "123456789012" not in event.safe_metadata["nested"]["tool_revision_id"]
    assert (
        "123456789012"
        not in assert_safe_metadata({"tool_revision_id": revision})["tool_revision_id"]
    )


def test_redaction_boundaries_after_non_ascii_text():
    value = "前缀sk-SyntheticSecretExample后缀"
    for project in (assert_safe_metadata, _safe_attributes):
        assert project({"summary": value})["summary"] == "前缀[REDACTED_API_KEY]后缀"
