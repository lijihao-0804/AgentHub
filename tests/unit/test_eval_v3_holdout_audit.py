"""Only canonical, typed top-level audit IDs survive phone-like numeric spans."""

import pytest

from packages.control_plane.audit import assert_safe_metadata
from packages.core.redaction import redact_value

PHONE_LIKE_ID = "d221a21c-dda3-4890-9599-7ad895435f06"


@pytest.mark.parametrize(
    "action,resource,key",
    [
        ("evaluation.holdout_answer_read", "evaluation_dataset_version", "dataset_id"),
        ("evaluation.holdout_answer_grant", "evaluation_dataset", "user_id"),
        ("evaluation.holdout_answer_revoke", "evaluation_dataset", "user_id"),
    ],
)
def test_holdout_audit_only_preserves_the_declared_uuid_field(action, resource, key):
    value = PHONE_LIKE_ID
    masked = redact_value(value)
    assert "[REDACTED_PHONE]" in masked
    info = {key: value, "details": value, "nested": [{key: value}]}
    settings = {"action": action, "resource_type": resource}
    assert assert_safe_metadata(info, **settings) == {
        key: value,
        "details": masked,
        "nested": [{key: masked}],
    }
    assert assert_safe_metadata(info, action="other", resource_type=resource)[key] == masked
    assert assert_safe_metadata(info, action=action, resource_type="other")[key] == masked
    for text in (
        "+1 202 555 0199",
        value + " text",
        value.upper(),
        value.replace("-4890-", "-1890-"),
    ):
        assert assert_safe_metadata({key: text}, **settings)[key] == redact_value(text) != text
