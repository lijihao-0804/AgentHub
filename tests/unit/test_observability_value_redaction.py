from __future__ import annotations

from packages.control_plane.audit import UnsafeAuditMetadata, assert_safe_metadata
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


def test_untrusted_object_never_stringified_as_trace_key():
    class Unsafe:
        def __str__(self):
            raise AssertionError("must not stringify")

    assert _safe_attributes({Unsafe(): "no", "nested": {Unsafe(): "no"}}) == {"nested": {}}
