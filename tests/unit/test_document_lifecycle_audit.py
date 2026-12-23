from unittest.mock import Mock

import pytest

from packages.control_plane.audit import append_audit
from packages.core.redaction import redact_value

FIELD = "superseded_by_document_id"
CI_ID = "9df52b44-9357-4316-b760-798afd42f32a"


def _audit(metadata, *, action="document_lifecycle_update", resource_type="document"):
    return append_audit(
        Mock(), action=action, resource_type=resource_type, request_id=None, safe_metadata=metadata
    ).safe_metadata


@pytest.mark.parametrize(
    "replacement",
    [CI_ID, "856fedac-027d-46c6-8fef-123456789012", "12345678-9012-4abc-9abc-abcdefabcdef"],
)
def test_document_replacement_preserves_phone_like_uuid_only_at_its_declared_location(replacement):
    masked = redact_value(replacement)
    assert "[REDACTED_PHONE]" in masked
    metadata = {FIELD: replacement, "detail": replacement, "nested": [{FIELD: replacement}]}
    assert _audit(metadata) == {FIELD: replacement, "detail": masked, "nested": [{FIELD: masked}]}
    assert _audit(metadata, action="document_upload")[FIELD] == masked
    assert _audit(metadata, resource_type="tool")[FIELD] == masked


@pytest.mark.parametrize(
    "value",
    [
        "+1 202 555 0199",
        f"contact {CI_ID}",
        f"{CI_ID} alice@example.com",
        CI_ID.upper(),
        CI_ID.replace("-4316-", "-1316-"),
        CI_ID.replace("-b760-", "-7760-"),
    ],
)
def test_document_replacement_redacts_untrusted_values(value):
    masked = redact_value(value)
    assert masked != value
    assert _audit({FIELD: value})[FIELD] == masked
