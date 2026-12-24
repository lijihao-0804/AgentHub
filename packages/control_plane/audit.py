from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.models import AuditLog
from packages.core.redaction import redact_value

_FORBIDDEN_METADATA_KEY = re.compile(
    r"(?:password|token|secret|credential|api[-_ ]?key|private[-_ ]?key|authorization|cookie)",
    re.IGNORECASE,
)


class UnsafeAuditMetadata(ValueError):
    """Raised when an audit payload attempts to include a secret-like field."""


def assert_safe_metadata(
    value: dict[str, Any], *, resource_type: str | None = None, action: str | None = None
) -> dict[str, Any]:
    # Numeric spans in canonical UUIDs can resemble phone numbers. Only
    # declared top-level identifiers may bypass value redaction.
    uuid_fields: tuple[str, ...] = ()
    if resource_type == "tool":
        uuid_fields = ("agent_version_id", "tool_revision_id")
    elif resource_type == "document" and action == "document_lifecycle_update":
        uuid_fields = ("superseded_by_document_id",)
    elif (
        resource_type == "evaluation_dataset_version" and action == "evaluation.holdout_answer_read"
    ):
        uuid_fields = ("dataset_id",)
    elif resource_type == "evaluation_dataset" and action in (
        "evaluation.holdout_answer_grant",
        "evaluation.holdout_answer_revoke",
    ):
        uuid_fields = ("user_id",)

    def redact(node: Any) -> Any:
        if isinstance(node, dict):
            result: dict[str, Any] = {}
            for key, child in node.items():
                if not isinstance(key, str) or _FORBIDDEN_METADATA_KEY.search(key):
                    raise UnsafeAuditMetadata("forbidden audit metadata key")
                # Dynamic keys can themselves contain PII. Omit the whole pair:
                # replacement keys would collide and retain the associated data.
                if redact_value(key) != key:
                    continue
                if (
                    node is value
                    and key in uuid_fields
                    and type(child) is str
                    and re.fullmatch(
                        r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                        child,
                    )
                ):
                    result[key] = child
                    continue
                result[key] = redact(child)
            return result
        elif isinstance(node, list):
            return [redact(child) for child in node]
        elif isinstance(node, tuple):
            return tuple(redact(child) for child in node)
        elif isinstance(node, str):
            return redact_value(node)
        return node

    return redact(value)


def append_audit(
    session: AsyncSession,
    *,
    action: str,
    resource_type: str,
    request_id: str | None,
    actor_user_id: UUID | None = None,
    organization_id: UUID | None = None,
    workspace_id: UUID | None = None,
    resource_id: str | None = None,
    safe_metadata: dict[str, Any] | None = None,
) -> AuditLog:
    metadata = assert_safe_metadata(safe_metadata or {}, resource_type=resource_type, action=action)
    entry = AuditLog(
        actor_user_id=actor_user_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        request_id=request_id,
        safe_metadata=metadata,
    )
    session.add(entry)
    return entry
