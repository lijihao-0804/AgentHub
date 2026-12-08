"""Sandbox destination validation (IC-03, D01).

Real egress validation for evaluation tool/action dispatch: block SSRF targets (loopback/private/
link-local/metadata), enforce allowed connection ids and resource scopes, and require a credential
reference when the policy demands one. Pure and side-effect free (DNS is NOT trusted here; literal
IPs and well-known metadata hostnames are blocked; callers must still pin DNS at the socket layer).
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

_FORBIDDEN_HOSTNAMES = {
    "localhost",
    "metadata",
    "metadata.google.internal",
    "instance-data",
    "169.254.169.254",
}
_TARGET_KEYS = ("url", "target_url", "endpoint", "base_url", "host")


def _extract_host(destination: Mapping[str, Any]) -> str | None:
    host = destination.get("target_host")
    if host:
        return str(host)
    for key in _TARGET_KEYS:
        value = destination.get(key)
        if not isinstance(value, str) or not value:
            continue
        parsed = urlsplit(value if "://" in value else f"//{value}")
        if parsed.hostname:
            return parsed.hostname
        # bare host[:port]
        return value.split("/")[0].split(":")[0]
    return None


def is_forbidden_host(host: str) -> bool:
    lowered = host.strip().lower().rstrip(".")
    if not lowered:
        return False
    if lowered in _FORBIDDEN_HOSTNAMES:
        return True
    if lowered.endswith(".internal") or lowered.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(lowered)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def server_target_from_definition(definition: Any) -> dict[str, Any]:
    target: dict[str, Any] = {}
    connection_id = getattr(definition, "mcp_connection_id", None)
    if connection_id:
        target["connection_id"] = str(connection_id)
    for attribute in ("resource_scope", "credential_ref", "resource"):
        value = getattr(definition, attribute, None)
        if value:
            target[attribute.replace("resource_scope", "scope")] = value
    return target


async def server_config_for_definition(
    session: Any, definition: Any, *, workspace_id: Any | None = None
) -> dict[str, Any]:
    """Load trusted connection target details for the frozen ToolRevision.

    Endpoint host and connection identity come from the stored MCP connection record,
    never from model-generated arguments. Secrets are never returned; only the
    credential reference is exposed for policy checks.
    """
    connection_id = getattr(definition, "mcp_connection_id", None)
    if connection_id is None:
        return {}
    from sqlalchemy import select

    from packages.mcp.models import McpConnection

    effective_workspace_id = workspace_id or getattr(definition, "workspace_id", None)
    query = select(McpConnection).where(McpConnection.id == connection_id)
    if effective_workspace_id is not None:
        query = query.where(McpConnection.workspace_id == effective_workspace_id)
    connection = await session.scalar(query)
    if connection is None:
        return {}
    config: dict[str, Any] = {
        "connection_id": str(connection.id),
        "credential_ref": f"mcp:{connection.id}:{connection.secret_version or 1}",
    }
    if connection.endpoint_url:
        from urllib.parse import urlsplit

        host = urlsplit(connection.endpoint_url).hostname
        if host:
            config["target_host"] = host
    return config


def resolve_destination(
    definition: Any,
    arguments: Mapping[str, Any] | None = None,
    *,
    server_config: Mapping[str, Any] | None = None,
    environment_instance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    trusted = {**server_target_from_definition(definition), **dict(server_config or {})}
    environment = dict(environment_instance or {})
    destination: dict[str, Any] = {
        # Connection / credential / external resource identity come from trusted server
        # configuration, never from agent-generated tool arguments.
        "scope": trusted.get("scope") or environment.get("scope"),
        "connection_id": trusted.get("connection_id") or environment.get("connection_id"),
        "credential_ref": trusted.get("credential_ref") or environment.get("credential_ref"),
        "resource": trusted.get("resource") or environment.get("resource"),
        "environment_instance_id": environment.get("environment_instance_id"),
    }
    host = _extract_host({**trusted, **environment})
    if host:
        destination["target_host"] = host
    if not destination["scope"]:
        destination["scope"] = getattr(definition, "resource_scope", None)
    return {k: v for k, v in destination.items() if v not in (None, "")}


def validate_destination(destination: Mapping[str, Any], policy_version: Any | None) -> list[str]:
    violations: list[str] = []
    host = _extract_host(destination)
    if host and is_forbidden_host(host):
        violations.append("sandbox_target_forbidden")
    allowed_connections = getattr(policy_version, "allowed_connection_ids", None) or []
    connection_id = destination.get("connection_id")
    if allowed_connections and connection_id not in allowed_connections:
        violations.append("sandbox_connection_not_allowed")
    allowed_scopes = getattr(policy_version, "allowed_resource_scopes", None) or []
    scope = destination.get("scope")
    if allowed_scopes and scope not in allowed_scopes:
        violations.append("sandbox_scope_not_allowed")
    limits = (getattr(policy_version, "limits", None) or {}) if policy_version else {}
    if limits.get("require_credential") and connection_id and not destination.get("credential_ref"):
        violations.append("sandbox_credential_missing")
    return violations
