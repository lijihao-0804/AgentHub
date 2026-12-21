"""Idempotently register the 4 local MCP servers and seed support customers.

Usage (requires local PostgreSQL + the 4 MCP servers running via start-agenthub.bat):
    python -m scripts.bootstrap_local_mcp [--workspace-id <UUID>]

Governance policy applied on import:
- READ tools: effect=READ, risk_level=LOW, approval_policy=NEVER
- WRITE tools (commerce, ops, literature):
  effect=WRITE, risk_level=HIGH, approval_policy=ALWAYS
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select

from packages.agent_runtime.tool_revisions import validate_tool_spec
from packages.control_plane.models import (
    OrganizationMembership,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import WORKSPACE_ADMIN, WORKSPACE_READ
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.mcp.service import McpConnectionService
from packages.tools.models import Customer
from packages.tools.validation import validate_executable_tool_spec


@dataclass(frozen=True, slots=True)
class LocalMcpToolGovernance:
    remote_name: str
    local_identity: str
    effect: str
    risk_level: str
    approval_policy: str
    timeout_seconds: int = 30


@dataclass(frozen=True, slots=True)
class LocalMcpServerSpec:
    connection_name: str
    endpoint_url: str
    tools: tuple[LocalMcpToolGovernance, ...]


LOCAL_MCP_CATALOG: tuple[LocalMcpServerSpec, ...] = (
    LocalMcpServerSpec(
        connection_name="commerce-mcp",
        endpoint_url="http://127.0.0.1:8943/mcp",
        tools=(
            LocalMcpToolGovernance("get_order", "commerce_get_order", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance(
                "get_refund_status", "commerce_get_refund_status", "READ", "LOW", "NEVER"
            ),
            LocalMcpToolGovernance(
                "issue_refund", "commerce_issue_refund", "WRITE", "HIGH", "ALWAYS", 60
            ),
        ),
    ),
    LocalMcpServerSpec(
        connection_name="ops-mcp",
        endpoint_url="http://127.0.0.1:8941/mcp",
        tools=(
            LocalMcpToolGovernance("query_metrics", "ops_query_metrics", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance("query_logs", "ops_query_logs", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance(
                "get_deployments", "ops_get_deployments", "READ", "LOW", "NEVER"
            ),
            LocalMcpToolGovernance("get_commit", "ops_get_commit", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance(
                "rollback_deployment", "ops_rollback_deployment", "WRITE", "HIGH", "ALWAYS", 60
            ),
        ),
    ),
    LocalMcpServerSpec(
        connection_name="warehouse-mcp",
        endpoint_url="http://127.0.0.1:8942/mcp",
        tools=(
            LocalMcpToolGovernance(
                "get_metric_definition", "wh_get_metric_definition", "READ", "LOW", "NEVER"
            ),
            LocalMcpToolGovernance("list_tables", "wh_list_tables", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance("describe_table", "wh_describe_table", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance("query_sql", "wh_query_sql", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance(
                "get_registration_conversion",
                "wh_get_registration_conversion",
                "READ",
                "LOW",
                "NEVER",
            ),
            LocalMcpToolGovernance(
                "get_order_activity", "wh_get_order_activity", "READ", "LOW", "NEVER"
            ),
            LocalMcpToolGovernance(
                "get_paying_user_counts", "wh_get_paying_user_counts", "READ", "LOW", "NEVER"
            ),
        ),
    ),
    LocalMcpServerSpec(
        connection_name="literature-mcp",
        endpoint_url="http://127.0.0.1:8931/mcp",
        tools=(
            LocalMcpToolGovernance("search_papers", "lit_search_papers", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance("get_paper", "lit_get_paper", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance("search_arxiv", "lit_search_arxiv", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance("get_citations", "lit_get_citations", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance("get_references", "lit_get_references", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance("export_bibtex", "lit_export_bibtex", "READ", "LOW", "NEVER"),
            LocalMcpToolGovernance(
                "fetch_paper_sections", "lit_fetch_paper_sections", "READ", "LOW", "NEVER"
            ),
            LocalMcpToolGovernance(
                "verify_citations", "lit_verify_citations", "READ", "LOW", "NEVER"
            ),
            LocalMcpToolGovernance(
                "get_topic_trend", "lit_get_topic_trend", "READ", "LOW", "NEVER"
            ),
            LocalMcpToolGovernance(
                "search_europepmc", "lit_search_europepmc", "READ", "LOW", "NEVER"
            ),
            LocalMcpToolGovernance(
                "list_library_papers", "lit_list_library_papers", "READ", "LOW", "NEVER"
            ),
            LocalMcpToolGovernance(
                "query_library_rag", "lit_query_library_rag", "READ", "LOW", "NEVER"
            ),
            LocalMcpToolGovernance(
                "save_paper_to_library", "lit_save_paper_to_library", "WRITE", "HIGH", "ALWAYS"
            ),
            LocalMcpToolGovernance(
                "ingest_paper_to_rag", "lit_ingest_paper_to_rag", "WRITE", "HIGH", "ALWAYS"
            ),
            LocalMcpToolGovernance(
                "download_paper_pdf", "lit_download_paper_pdf", "WRITE", "HIGH", "ALWAYS", 60
            ),
            LocalMcpToolGovernance(
                "list_research_profiles", "lit_list_research_profiles", "READ", "LOW", "NEVER"
            ),
        ),
    ),
)

# Strict per-agent MCP & builtin tool isolation allowlists.
# Each agent surface may ONLY bind tools from its own domain MCP server plus
# explicitly permitted builtin tools. Cross-domain tool leakage is rejected.
AGENT_KIND_MCP_ISOLATION: dict[str, dict[str, tuple[str, ...]]] = {
    "support": {
        "mcp_connections": ("commerce-mcp",),
        "builtin_tools": ("query_customer", "search_knowledge", "create_ticket"),
    },
    "incident": {
        "mcp_connections": ("ops-mcp",),
        "builtin_tools": ("search_knowledge", "create_ticket"),
    },
    "analysis": {
        "mcp_connections": ("warehouse-mcp",),
        "builtin_tools": ("calculator", "search_knowledge"),
    },
    "research": {
        "mcp_connections": ("literature-mcp",),
        "builtin_tools": ("search_knowledge", "query_wiki"),
    },
    "general": {
        "mcp_connections": (),
        "builtin_tools": ("calculator", "search_knowledge", "query_wiki"),
    },
}


def allowed_tools_for_agent_kind(agent_kind: str) -> frozenset[str]:
    """Return the exact set of builtin + MCP local tool identities allowed for an agent kind."""
    policy = AGENT_KIND_MCP_ISOLATION.get(agent_kind)
    if policy is None:
        raise ValueError(f"Unknown agent_kind: {agent_kind}")
    allowed = set(policy["builtin_tools"])
    allowed_conns = set(policy["mcp_connections"])
    for spec in LOCAL_MCP_CATALOG:
        if spec.connection_name in allowed_conns:
            allowed.update(tool.local_identity for tool in spec.tools)
    return frozenset(allowed)


def validate_agent_tool_isolation(
    agent_kind: str, bound_tool_identities: list[str] | tuple[str, ...]
) -> None:
    """Fail closed if an agent binds any tool outside its domain MCP allowlist."""
    allowed = allowed_tools_for_agent_kind(agent_kind)
    forbidden = sorted(set(bound_tool_identities) - allowed)
    if forbidden:
        raise ValueError(
            f"Agent kind {agent_kind!r} attempted to bind cross-domain tools: {forbidden}"
        )


# Matching customers for apps/commerce_mcp/commerce_data.py so query_customer +
# commerce-mcp + create_ticket operate over the exact same customer_ref keys.
SEEDED_SUPPORT_CUSTOMERS: tuple[dict[str, str], ...] = (
    {"customer_ref": "CUS-10291", "name": "Lin Wei", "email": "lin.wei@example.test"},
    {"customer_ref": "CUS-10344", "name": "Chen Mei", "email": "chen.mei@example.test"},
    {"customer_ref": "CUS-10388", "name": "Zhang Hao", "email": "zhang.hao@example.test"},
    {"customer_ref": "CUS-10402", "name": "Wang Jun", "email": "wang.jun@example.test"},
)


async def seed_support_customers(session, *, workspace_id: UUID) -> dict[str, int]:
    created = 0
    existing = 0
    for row in SEEDED_SUPPORT_CUSTOMERS:
        found = await session.scalar(
            select(Customer).where(
                Customer.workspace_id == workspace_id,
                Customer.customer_ref == row["customer_ref"],
            )
        )
        if found is not None:
            existing += 1
            continue
        session.add(
            Customer(
                workspace_id=workspace_id,
                customer_ref=row["customer_ref"],
                name=row["name"],
                email=row["email"],
            )
        )
        created += 1
    if created:
        await session.commit()
    return {"created": created, "existing": existing}


async def _reconcile_existing_tool(
    session: Any,
    *,
    workspace_id: UUID,
    connection_id: UUID,
    expected: LocalMcpToolGovernance,
) -> tuple[str, dict[str, Any]]:
    """Inspect an existing tool on 409 conflict and distinguish VERIFIED vs DRIFT vs FAILED."""

    from sqlalchemy import desc

    from packages.agent_runtime.models import Tool, ToolRevision

    tool = await session.scalar(
        select(Tool).where(
            Tool.workspace_id == workspace_id,
            Tool.name == expected.local_identity,
        )
    )
    if tool is None:
        return (
            "FAILED",
            {
                "identity": expected.local_identity,
                "reason": "CONFLICT_TOOL_NOT_FOUND",
            },
        )
    if not tool.enabled:
        return "FAILED", {"identity": expected.local_identity, "reason": "TOOL_DISABLED"}
    revision = await session.scalar(
        select(ToolRevision)
        .where(
            ToolRevision.workspace_id == workspace_id,
            ToolRevision.tool_id == tool.id,
        )
        .order_by(desc(ToolRevision.revision_number))
        .limit(1)
    )
    if revision is None or not isinstance(revision.spec, dict):
        return (
            "FAILED",
            {
                "identity": expected.local_identity,
                "reason": "MISSING_TOOL_REVISION",
            },
        )
    spec = revision.spec
    mismatches: dict[str, dict[str, Any]] = {}
    binding = spec.get("mcp")
    if not isinstance(binding, dict):
        return "FAILED", {"identity": expected.local_identity, "reason": "INVALID_MCP_BINDING"}
    actual_conn = str(binding.get("connection_id") or "")
    if actual_conn != str(connection_id):
        mismatches["mcp_connection_id"] = {"actual": actual_conn, "expected": str(connection_id)}
    if binding.get("tool_name") != expected.remote_name:
        mismatches["mcp_tool_name"] = {
            "actual": binding.get("tool_name"),
            "expected": expected.remote_name,
        }
    checks = {
        "kind": "mcp",
        "identity": expected.local_identity,
        "effect": expected.effect,
        "risk_level": expected.risk_level,
        "approval_policy": expected.approval_policy,
        "timeout_seconds": expected.timeout_seconds,
    }
    for key, exp_val in checks.items():
        act_val = spec.get(key)
        if act_val != exp_val:
            mismatches[key] = {"actual": act_val, "expected": exp_val}
    if mismatches:
        return (
            "DRIFT",
            {
                "identity": expected.local_identity,
                "tool_id": str(tool.id),
                "revision_number": revision.revision_number,
                "mismatches": mismatches,
            },
        )
    # An older import can match governance yet fail the publication gates.
    try:
        validate_executable_tool_spec(validate_tool_spec(spec))
    except AgentHubError as exc:
        return "FAILED", {"identity": expected.local_identity, "reason": exc.code}
    if canonical_json_hash(spec) != revision.spec_hash:
        return "FAILED", {"identity": expected.local_identity, "reason": "INVALID_REVISION_HASH"}
    return ("VERIFIED", {"identity": expected.local_identity})


async def bootstrap_workspace(workspace_id: UUID | None = None) -> dict[str, Any]:
    settings = get_settings()
    engine, factory = create_database(settings.database_url)
    try:
        async with factory() as session:
            if workspace_id is None:
                ws = await session.scalar(select(Workspace).order_by(Workspace.created_at))
                if ws is None:
                    raise RuntimeError("No workspace found in database.")
                workspace_id = ws.id
            else:
                ws = await session.scalar(select(Workspace).where(Workspace.id == workspace_id))
                if ws is None:
                    raise RuntimeError(f"Workspace {workspace_id} not found.")

            member = await session.scalar(
                select(WorkspaceMembership).where(WorkspaceMembership.workspace_id == workspace_id)
            )
            if member is None:
                raise RuntimeError("No workspace member found to own MCP registrations.")
            org_member = await session.scalar(
                select(OrganizationMembership).where(
                    OrganizationMembership.organization_id == ws.organization_id,
                    OrganizationMembership.user_id == member.user_id,
                )
            )
            ctx = WorkspaceExecutionContext(
                organization=OrganizationContext(
                    principal=PrincipalContext(
                        request_id="bootstrap-local-mcp",
                        trace_id="bootstrap-local-mcp",
                        user_id=str(member.user_id),
                    ),
                    organization_id=str(ws.organization_id),
                    org_role=org_member.role if org_member else "ADMIN",
                ),
                workspace_id=str(workspace_id),
                workspace_role="ADMIN",
                permissions=frozenset(
                    {WORKSPACE_ADMIN, WORKSPACE_READ, "tool_create", "tool_edit"}
                ),
            )

            customers_summary = await seed_support_customers(session, workspace_id=workspace_id)
            service = McpConnectionService(settings=settings)
            existing_conns = {
                conn["name"]: conn for conn in await service.list_connections(session, context=ctx)
            }
            imported: dict[str, list[str]] = {}
            verified: dict[str, list[str]] = {}
            drifted: dict[str, list[dict[str, Any]]] = {}
            failed: dict[str, list[dict[str, Any]]] = {}

            for spec in LOCAL_MCP_CATALOG:
                conn = existing_conns.get(spec.connection_name)
                if conn is None:
                    conn = await service.create_connection(
                        session,
                        context=ctx,
                        name=spec.connection_name,
                        endpoint_url=spec.endpoint_url,
                        auth_type="NONE",
                        secret=None,
                        enabled=True,
                    )
                conn_id = UUID(str(conn["id"]))
                imported[spec.connection_name] = []
                verified[spec.connection_name] = []
                drifted[spec.connection_name] = []
                failed[spec.connection_name] = []
                if conn.get("endpoint_url", spec.endpoint_url) != spec.endpoint_url:
                    failed[spec.connection_name].append(
                        {"connection": spec.connection_name, "reason": "MCP_ENDPOINT_MISMATCH"}
                    )
                    continue
                if not conn.get("enabled", True):
                    failed[spec.connection_name].append(
                        {
                            "connection": spec.connection_name,
                            "reason": "MCP_CONNECTION_DISABLED",
                        }
                    )
                    continue
                for tool in spec.tools:
                    try:
                        await service.import_tool(
                            session,
                            context=ctx,
                            connection_id=conn_id,
                            remote_tool_name=tool.remote_name,
                            identity=tool.local_identity,
                            name=tool.local_identity,
                            effect=tool.effect,
                            risk_level=tool.risk_level,
                            approval_policy=tool.approval_policy,
                            timeout_seconds=tool.timeout_seconds,
                        )
                        imported[spec.connection_name].append(tool.local_identity)
                    except Exception as exc:  # noqa: BLE001
                        # A changed discovery connection also returns 409. Only
                        # a creation conflict can be reconciled by local identity.
                        if getattr(exc, "code", None) != "TOOL_CREATE_FAILED":
                            failed[spec.connection_name].append(
                                {
                                    "identity": tool.local_identity,
                                    "code": getattr(exc, "code", type(exc).__name__),
                                    "message": str(exc),
                                }
                            )
                            continue
                        status, detail = await _reconcile_existing_tool(
                            session,
                            workspace_id=workspace_id,
                            connection_id=conn_id,
                            expected=tool,
                        )
                        if status == "VERIFIED":
                            verified[spec.connection_name].append(tool.local_identity)
                        elif status == "DRIFT":
                            drifted[spec.connection_name].append(detail)
                        else:
                            failed[spec.connection_name].append(detail)

            return {
                "workspace_id": str(workspace_id),
                "customers": customers_summary,
                "imported_tools": imported,
                "verified_tools": verified,
                "governance_drift": drifted,
                "failed_tools": failed,
            }
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Bootstrap local MCP servers & support customers")
    parser.add_argument("--workspace-id", type=UUID, default=None)
    args = parser.parse_args()
    summary = asyncio.run(bootstrap_workspace(args.workspace_id))
    # Every declared tool is required. A verified repeat import counts as
    # present, while disabled connections and governance drift remain failures.
    missing = {}
    for spec in LOCAL_MCP_CATALOG:
        name = spec.connection_name
        present = set(summary.get("imported_tools", {}).get(name, ()))
        present.update(summary.get("verified_tools", {}).get(name, ()))
        absent = [tool.local_identity for tool in spec.tools if tool.local_identity not in present]
        if absent:
            missing[name] = absent
    summary["missing_tools"] = missing
    print(summary)
    if (
        missing
        or any(summary["failed_tools"].values())
        or any(summary["governance_drift"].values())
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
