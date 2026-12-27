"""Workspace-scoped management of remote MCP connections.

This layer owns authorization, workspace scoping, secret handling and the
lifecycle rules; it never speaks MCP. Everything protocol-shaped is delegated
to :class:`packages.mcp.client.McpClientAdapter`, which hands back normalized
values and stable failure codes.
"""

from __future__ import annotations

from typing import Any, Literal, NoReturn
from uuid import UUID, uuid4

from sqlalchemy import Row, func, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import Tool, ToolRevision
from packages.agent_runtime.tool_revisions import validate_tool_spec
from packages.control_plane.audit import append_audit
from packages.control_plane.rbac import WORKSPACE_ADMIN, WORKSPACE_READ
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings, get_settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.mcp.auth import McpContextPolicy, auth_header_name, signed_headers, valid_oauth_token
from packages.mcp.client import (
    McpClientAdapter,
    McpConnectionTarget,
    McpRemoteError,
    NormalizedMcpTool,
)
from packages.mcp.managed_stdio import managed_pin
from packages.mcp.models import McpAuthType, McpConnection
from packages.mcp.production import admit_connection_rate, production_mcp_adapter
from packages.mcp.rate_limit import RATE_LIMIT
from packages.mcp.security import (
    McpSecretCipher,
    McpSecretError,
    McpTargetError,
    parse_endpoint_url,
)
from packages.mcp.strategy import McpWriteStrategy, validate_registration
from packages.tools.contracts import ToolApprovalPolicy, ToolEffect, ToolRisk
from packages.tools.validation import is_valid_tool_identity, validate_executable_tool_spec

# The existing workspace-operational permission. A developer who may edit tools
# may verify and inspect a connection an administrator approved; only an
# administrator may create one or touch its credential. No new permission is
# introduced by 3A.
TOOL_EDIT = "tool_edit"
TOOL_CREATE = "tool_create"

MAX_NAME_LENGTH = 128

MCP_TOOL_NOT_FOUND = "MCP_TOOL_NOT_FOUND"

NOT_FOUND = "MCP_CONNECTION_NOT_FOUND"
NOT_FOUND_MESSAGE = "The MCP connection was not found."


def _workspace_id(context: WorkspaceExecutionContext) -> UUID:
    try:
        return UUID(context.workspace_id)
    except (TypeError, ValueError):
        raise AgentHubError("INVALID_WORKSPACE", "Workspace context is invalid.", 500) from None


def _principal_id(context: WorkspaceExecutionContext) -> UUID:
    try:
        if context.user_id is None:
            raise ValueError
        return UUID(context.user_id)
    except (TypeError, ValueError):
        raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401) from None


def _require(context: WorkspaceExecutionContext, permission: str) -> UUID:
    if permission not in context.permissions:
        raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
    return _workspace_id(context)


def _audit(
    session: AsyncSession,
    context: WorkspaceExecutionContext,
    operation: str,
    connection_id: UUID | None = None,
    **metadata: Any,
) -> None:
    # Closed call sites pass only flags, counts, identifiers and policy enums.
    # Never copy endpoint URLs, arguments, credentials or remote descriptions.
    organization = getattr(context, "organization", None)
    org_id = getattr(organization, "organization_id", None)
    user_id = getattr(context, "user_id", None)
    append_audit(
        session,
        action=f"mcp.connection.{operation}",
        resource_type="mcp_connection",
        resource_id=str(connection_id) if connection_id else None,
        workspace_id=_workspace_id(context),
        actor_user_id=UUID(str(user_id)) if user_id else None,
        organization_id=UUID(str(org_id)) if org_id else None,
        request_id=getattr(context, "request_id", None),
        safe_metadata=metadata,
    )


def _not_found() -> NoReturn:
    # The same answer whether the id belongs to another workspace or to nobody:
    # a 404 that varied would turn this endpoint into an existence oracle.
    raise AgentHubError(NOT_FOUND, NOT_FOUND_MESSAGE, 404)


def _auth_type(value: str) -> McpAuthType:
    try:
        return McpAuthType(value)
    except ValueError:
        raise AgentHubError(
            "MCP_AUTH_TYPE_INVALID", "The auth type is not supported.", 422
        ) from None


def _validated_name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > MAX_NAME_LENGTH:
        raise AgentHubError("MCP_CONNECTION_INVALID", "The connection name is invalid.", 422)
    return name


def _validate_stdio_options(
    auth: McpAuthType, policy: McpContextPolicy, strategy: McpWriteStrategy
) -> None:
    if auth is not McpAuthType.NONE or policy.enabled or strategy.forward_idempotency_key:
        raise AgentHubError("MCP_AUTH_INVALID", "Managed stdio cannot use HTTP headers.", 422)


def _validated_endpoint(value: str) -> str:
    try:
        return parse_endpoint_url(value).url
    except McpTargetError:
        raise AgentHubError(
            "MCP_ENDPOINT_INVALID",
            "The endpoint must be an absolute http or https URL without credentials.",
            422,
        ) from None


def _validated_governance(
    *,
    effect: str,
    risk_level: str,
    approval_policy: str,
    timeout_seconds: int | None,
) -> dict[str, Any]:
    """Settle how a remote tool will be governed, from what the operator said.

    Nothing here consults the server's annotations. ``readOnlyHint`` and its
    siblings are the remote's own description of itself, which is exactly the
    party whose claims cannot decide whether AgentHub will let a call through
    unattended. Effect, risk and approval policy are always stated explicitly by
    the workspace, and a write that could run without a human is refused.
    """

    if effect not in {item.value for item in ToolEffect}:
        raise AgentHubError("MCP_TOOL_GOVERNANCE_INVALID", "The effect is invalid.", 422)
    if risk_level not in {item.value for item in ToolRisk}:
        raise AgentHubError("MCP_TOOL_GOVERNANCE_INVALID", "The risk level is invalid.", 422)
    if approval_policy not in {item.value for item in ToolApprovalPolicy}:
        raise AgentHubError("MCP_TOOL_GOVERNANCE_INVALID", "The approval policy is invalid.", 422)
    always = ToolApprovalPolicy.ALWAYS.value
    if effect == ToolEffect.WRITE.value and approval_policy != always:
        raise AgentHubError(
            "MCP_TOOL_GOVERNANCE_INVALID",
            "A remote WRITE tool must always require approval.",
            422,
        )
    if risk_level == ToolRisk.HIGH.value and approval_policy != always:
        raise AgentHubError(
            "MCP_TOOL_GOVERNANCE_INVALID",
            "A high-risk remote tool must always require approval.",
            422,
        )
    # Governed reads use ToolRuntime's verified CLAIMED read fence. They
    # remain reads, and never enter the remote WRITE executor.
    return {
        "effect": effect,
        "risk_level": risk_level,
        "approval_policy": approval_policy,
        "timeout_seconds": timeout_seconds if timeout_seconds is not None else 30,
    }


def _remote_tool(tools: tuple[NormalizedMcpTool, ...], remote_tool_name: str) -> NormalizedMcpTool:
    for entry in tools:
        if entry.name == remote_tool_name:
            return entry
    # Nothing is created for a tool the server is not currently offering: a Tool
    # whose schema was invented locally would be a contract nobody agreed to.
    raise AgentHubError(MCP_TOOL_NOT_FOUND, "The remote MCP server does not offer that tool.", 422)


def _contract(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "description": entry["description"] or "",
        "input_schema": entry["input_schema"],
        "output_schema": entry["output_schema"],
    }


def _changes(spec: dict[str, Any], contract: dict[str, Any]) -> list[str]:
    current = {
        "description": spec.get("description") or "",
        "input_schema": spec["input_schema"],
        "output_schema": spec["mcp"].get("output_schema"),
    }
    return [
        field
        for field in contract
        if canonical_json_hash(contract[field]) != canonical_json_hash(current[field])
    ]


async def _discovery_state(
    session: AsyncSession, workspace_id: UUID, connection_id: UUID, *, lock: bool = False
) -> Row[Any] | None:
    # Never hold a row lock across remote I/O. Read scalar columns so the
    # identity map cannot mask a concurrent edit when we lock before writing.
    query = select(
        McpConnection.updated_at, McpConnection.secret_version, McpConnection.context_policy
    ).where(
        McpConnection.workspace_id == workspace_id,
        McpConnection.id == connection_id,
        McpConnection.enabled.is_(True),
    )
    return (await session.execute(query.with_for_update() if lock else query)).first()


async def _latest_imports(
    session: AsyncSession,
    workspace_id: UUID,
    connection_id: UUID,
    tool_ids: list[UUID] | None = None,
) -> list[ToolRevision]:
    # Select the latest across ALL sources before filtering the binding. An old
    # MCP revision must never revive a tool since moved to another connection.
    latest = select(
        ToolRevision.tool_id, func.max(ToolRevision.revision_number).label("number")
    ).where(ToolRevision.workspace_id == workspace_id)
    if tool_ids is not None:
        latest = latest.where(ToolRevision.tool_id.in_(tool_ids))
    heads = latest.group_by(ToolRevision.tool_id).subquery()
    result = await session.scalars(
        select(ToolRevision)
        .join(
            heads,
            (ToolRevision.tool_id == heads.c.tool_id)
            & (ToolRevision.revision_number == heads.c.number),
        )
        .where(
            ToolRevision.workspace_id == workspace_id,
            ToolRevision.spec["kind"].astext == "mcp",
            ToolRevision.spec["mcp"]["connection_id"].astext == str(connection_id),
        )
        .order_by(ToolRevision.tool_id)
    )
    return list(result)


class McpConnectionService:
    """Management operations with explicit workspace and permission guards."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        adapter: McpClientAdapter | None = None,
        cipher: McpSecretCipher | None = None,
    ) -> None:
        self._settings = settings
        self._adapter = adapter
        self._cipher = cipher

    # -- dependencies ------------------------------------------------------

    @property
    def settings(self) -> Settings:
        return self._settings if self._settings is not None else get_settings()

    @property
    def adapter(self) -> McpClientAdapter:
        if self._adapter is not None:
            return self._adapter
        return production_mcp_adapter(self.settings)

    @property
    def cipher(self) -> McpSecretCipher:
        if self._cipher is None:
            try:
                return McpSecretCipher.from_settings(self.settings)
            except McpSecretError as exc:
                raise AgentHubError(
                    "MCP_SECRET_ENCRYPTION_UNAVAILABLE",
                    "MCP secret encryption is not configured.",
                    500,
                ) from exc
        return self._cipher

    # -- reads -------------------------------------------------------------

    async def list_connections(
        self, session: AsyncSession, context: WorkspaceExecutionContext
    ) -> list[dict[str, Any]]:
        workspace_id = _require(context, WORKSPACE_READ)
        result = await session.execute(
            self._safe_projection()
            .where(McpConnection.workspace_id == workspace_id)
            .order_by(McpConnection.created_at, McpConnection.id)
        )
        rows = [dict(row._mapping) for row in result]
        _audit(session, context, "list", count=len(rows))
        await session.commit()
        return rows

    async def get_connection(
        self, session: AsyncSession, context: WorkspaceExecutionContext, connection_id: UUID
    ) -> dict[str, Any]:
        workspace_id = _require(context, WORKSPACE_READ)
        row = await self._safe_row(session, workspace_id, connection_id)
        if row is None:
            _not_found()
        _audit(session, context, "get", connection_id)
        await session.commit()
        return row

    # -- writes ------------------------------------------------------------

    async def create_connection(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        *,
        name: str,
        endpoint_url: str,
        auth_type: str,
        secret: str | None,
        enabled: bool,
        auth_header: str | None = None,
        context_policy: McpContextPolicy | None = None,
        write_strategy: McpWriteStrategy | None = None,
    ) -> dict[str, Any]:
        workspace_id = _require(context, WORKSPACE_ADMIN)
        created_by = _principal_id(context)
        resolved_auth = _auth_type(auth_type)
        try:
            auth_header_name(resolved_auth, auth_header)
            policy = McpContextPolicy.model_validate(
                context_policy if context_policy is not None else {}
            )
        except ValueError:
            raise AgentHubError(
                "MCP_AUTH_INVALID", "Invalid header or context policy.", 422
            ) from None
        strategy = McpWriteStrategy.model_validate(write_strategy or {})
        pin = None
        if endpoint_url.startswith("stdio:"):
            _validate_stdio_options(resolved_auth, policy, strategy)
            try:
                pin = managed_pin(endpoint_url, workspace_id)
            except McpTargetError:
                raise AgentHubError(
                    "MCP_TARGET_FORBIDDEN", "Managed MCP service unavailable.", 422
                ) from None
        endpoint = endpoint_url if pin else _validated_endpoint(endpoint_url)
        if resolved_auth is McpAuthType.OAUTH2 and not endpoint.lower().startswith("https://"):
            raise AgentHubError("MCP_AUTH_INVALID", "OAuth2 requires HTTPS.", 422)
        ciphertext = self._secret_for(resolved_auth, secret)

        connection = McpConnection(
            workspace_id=workspace_id,
            name=_validated_name(name),
            endpoint_url=endpoint,
            auth_type=resolved_auth.value,
            auth_header=auth_header,
            context_policy=policy.model_dump(mode="json"),
            secret_ciphertext=ciphertext,
            secret_version=1 if ciphertext is not None else None,
            enabled=enabled,
            created_by=created_by,
        )
        connection.id = pin.connection_id if pin is not None else uuid4()
        if strategy.reconcile_tools:
            raise AgentHubError("MCP_STRATEGY_INVALID", "Register receipt tools after import.", 422)
        connection.write_strategy = strategy.model_dump(mode="json")
        _audit(session, context, "create", connection.id, enabled=enabled, auth=resolved_auth.value)
        session.add(connection)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "MCP_CONNECTION_CREATE_FAILED",
                "The MCP connection could not be created.",
                409,
            ) from exc
        return await self._view(session, workspace_id, connection.id)

    async def patch_connection(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        connection_id: UUID,
        values: dict[str, Any],
    ) -> dict[str, Any]:
        """Update name, availability or write policy. The endpoint and auth type are settled.

        A connection is the identity of one remote server under one credential.
        Letting either be edited in place would let everything already pointing
        at it be redirected without leaving a trace, which is precisely the
        property 3B's publish freezing will need to rely on. Pointing at a
        different server means creating a different connection.
        """

        workspace_id = _require(context, WORKSPACE_ADMIN)
        # Settled before the row is read: an attempt to repoint a connection is
        # refused outright rather than after a partial application.
        if set(values) - {"name", "enabled", "write_strategy", "context_policy"}:
            raise AgentHubError(
                "MCP_CONNECTION_IMMUTABLE",
                "Only the name, enabled flag, context policy and write strategy can be changed.",
                422,
            )
        connection = await self._locked(session, workspace_id, connection_id)
        if connection.endpoint_url.startswith("stdio:"):
            try:
                _validate_stdio_options(
                    _auth_type(connection.auth_type),
                    McpContextPolicy.model_validate(
                        values.get("context_policy", connection.context_policy or {})
                    ),
                    McpWriteStrategy.model_validate(
                        values.get("write_strategy", connection.write_strategy or {})
                    ),
                )
            except ValueError:
                raise AgentHubError(
                    "MCP_AUTH_INVALID", "Invalid managed service policy.", 422
                ) from None
        for key, value in values.items():
            if key == "context_policy":
                try:
                    value = McpContextPolicy.model_validate(value).model_dump(mode="json")
                except ValueError:
                    raise AgentHubError(
                        "MCP_CONTEXT_INVALID", "Invalid context policy.", 422
                    ) from None
            if key == "write_strategy":
                strategy = McpWriteStrategy.model_validate(value)
                await validate_registration(session, workspace_id, connection_id, strategy)
                value = strategy.model_dump(mode="json")
            setattr(connection, key, _validated_name(value) if key == "name" else value)
        _audit(session, context, "patch", connection_id, fields=sorted(values))
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "MCP_CONNECTION_UPDATE_FAILED",
                "The MCP connection could not be updated.",
                409,
            ) from exc
        return await self._view(session, workspace_id, connection_id)

    async def rotate_secret(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        connection_id: UUID,
        secret: str,
    ) -> dict[str, Any]:
        workspace_id = _require(context, WORKSPACE_ADMIN)
        connection = await self._locked(session, workspace_id, connection_id)
        if _auth_type(connection.auth_type) is McpAuthType.NONE:
            raise AgentHubError(
                "MCP_AUTH_NOT_CONFIGURED",
                "This connection does not use credentials.",
                409,
            )
        connection.secret_ciphertext = self._secret_for(_auth_type(connection.auth_type), secret)
        connection.secret_version = (connection.secret_version or 0) + 1
        _audit(session, context, "rotate", connection_id, version=connection.secret_version)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "MCP_CONNECTION_ROTATE_FAILED",
                "The MCP connection secret could not be rotated.",
                409,
            ) from exc
        return await self._view(session, workspace_id, connection_id)

    # -- remote operations -------------------------------------------------

    async def _admit_remote(self, workspace_id: UUID, connection_id: UUID) -> None:
        refusal = await admit_connection_rate(self.settings, workspace_id, connection_id)
        if refusal:
            raise AgentHubError(
                refusal,
                "Remote MCP admission was refused.",
                429 if refusal == RATE_LIMIT else 503,
                headers={"Retry-After": "1"},
            )

    async def test_connection(
        self, session: AsyncSession, context: WorkspaceExecutionContext, connection_id: UUID
    ) -> dict[str, Any]:
        """Handshake with the remote and report its health. Runs no tool."""

        workspace_id = _require(context, TOOL_EDIT)
        target, secret = await self._outbound(session, workspace_id, connection_id, context)
        await self._admit_remote(workspace_id, connection_id)
        outcome = await self.adapter.test_connection(target, secret)
        _audit(session, context, "test", connection_id, status=outcome.status)
        await session.commit()
        return {
            "connection_id": connection_id,
            "status": outcome.status,
            "failure_code": outcome.failure.failure_code if outcome.failure is not None else None,
            "latency_ms": outcome.latency_ms,
            "protocol_version": outcome.server.protocol_version if outcome.server else None,
            "server_name": outcome.server.server_name if outcome.server else None,
        }

    async def discover_tools(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        connection_id: UUID,
        *,
        _operation: Literal["discover", "diff", "sync"] = "discover",
    ) -> dict[str, Any]:
        """Read the remote's tool catalog. No tools are imported.

        The result describes only what the server declared. Nothing here is an
        AgentHub Tool, and no effect, risk level, approval policy or execution
        kind is inferred: those are governance decisions taken later, against a
        catalog a human has looked at.
        """

        workspace_id = _require(context, TOOL_EDIT)
        target, secret = await self._outbound(session, workspace_id, connection_id, context)
        await self._admit_remote(workspace_id, connection_id)
        try:
            outcome = await self.adapter.discover_tools(target, secret)
        except McpRemoteError as exc:
            _audit(session, context, _operation, connection_id, status="failed")
            await session.commit()
            # A failure must not look like "this server has no tools".
            raise AgentHubError(
                exc.failure_code, "Tool discovery against the remote MCP server failed.", 502
            ) from None
        if _operation != "sync":
            _audit(session, context, _operation, connection_id, count=len(outcome.tools))
            await session.commit()
        return {
            "connection_id": connection_id,
            "protocol_version": outcome.server.protocol_version if outcome.server else None,
            "server_name": outcome.server.server_name if outcome.server else None,
            "tools": [
                {
                    "name": entry.name,
                    "title": entry.title,
                    "description": entry.description,
                    "input_schema": entry.input_schema,
                    "output_schema": entry.output_schema,
                    "remote_annotations": entry.remote_annotations,
                }
                for entry in outcome.tools
            ],
        }

    async def import_tool(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        connection_id: UUID,
        *,
        remote_tool_name: str,
        identity: str,
        name: str | None,
        effect: str,
        risk_level: str,
        approval_policy: str,
        timeout_seconds: int | None,
    ) -> tuple[Tool, ToolRevision]:
        """Import one remote tool as a governed AgentHub Tool at revision 1.

        The caller chooses the governance and the logical name it will be known
        by; the contract itself — the remote name, the schemas, the description
        — is read from the server as part of this call. A catalog the browser
        happened to show a few minutes ago is not evidence of what the server
        offers now, so the listing is taken again here and the named tool must
        still be in it.
        """

        workspace_id = _require(context, TOOL_CREATE)
        created_by = _principal_id(context)
        governance = _validated_governance(
            effect=effect,
            risk_level=risk_level,
            approval_policy=approval_policy,
            timeout_seconds=timeout_seconds,
        )
        if not is_valid_tool_identity(identity):
            raise AgentHubError(
                "MCP_TOOL_IDENTITY_INVALID",
                "The tool identity must be 1-64 characters of letters, digits, '_' or '-'.",
                422,
            )

        state = await _discovery_state(session, workspace_id, connection_id)
        target, secret = await self._outbound(session, workspace_id, connection_id, context)
        await self._admit_remote(workspace_id, connection_id)
        try:
            outcome = await self.adapter.discover_tools(target, secret)
        except McpRemoteError as exc:
            raise AgentHubError(
                exc.failure_code, "Tool discovery against the remote MCP server failed.", 502
            ) from None
        remote = _remote_tool(outcome.tools, remote_tool_name)

        spec = {
            "kind": "mcp",
            "identity": identity,
            "description": remote.description or "",
            "input_schema": remote.input_schema,
            "effect": governance["effect"],
            "risk_level": governance["risk_level"],
            "approval_policy": governance["approval_policy"],
            "timeout_seconds": governance["timeout_seconds"],
            "mcp": {
                "connection_id": str(connection_id),
                "tool_name": remote.name,
                "output_schema": remote.output_schema,
            },
        }
        # The same two gates every revision passes: no credential-shaped key may
        # reach the spec, and the spec must be executable as written.
        spec = validate_executable_tool_spec(validate_tool_spec(spec))

        tool = Tool(
            workspace_id=workspace_id,
            name=(name.strip() if name and name.strip() else identity),
            description=spec["description"] or None,
            enabled=True,
        )
        try:
            if state is None or state != await _discovery_state(
                session, workspace_id, connection_id, lock=True
            ):
                raise AgentHubError(
                    "MCP_IMPORT_CONFLICT", "Connection changed. Refresh and retry.", 409
                )
            session.add(tool)
            # One transaction: a Tool without the revision that gives it a
            # contract is not a state this workspace should ever be left in.
            await session.flush()
            revision = ToolRevision(
                workspace_id=workspace_id,
                tool_id=tool.id,
                revision_number=1,
                spec=spec,
                spec_hash=canonical_json_hash(spec),
                created_by=created_by,
            )
            session.add(revision)
            _audit(
                session,
                context,
                "import",
                connection_id,
                tool_id=str(tool.id),
                effect=spec["effect"],
                risk=spec["risk_level"],
                approval=spec["approval_policy"],
            )
            # Return loaded snapshots. A later discovery rolls back its read
            # transaction before network I/O, expiring even previously committed
            # objects in this session. Accessing those attributes would then
            # trigger implicit async SQL. Detach only this pair after both
            # inserts and the audit have flushed, still in one transaction.
            await session.flush()
            session.expunge(revision)
            session.expunge(tool)
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "TOOL_CREATE_FAILED", "The tool could not be created.", 409
            ) from exc
        except Exception:
            await session.rollback()
            raise
        return tool, revision

    async def diff_discovered_tools(
        self, session: AsyncSession, context: WorkspaceExecutionContext, connection_id: UUID
    ) -> list[dict[str, Any]]:
        workspace_id = _require(context, TOOL_EDIT)
        catalog = await self.discover_tools(session, context, connection_id, _operation="diff")
        remote = {entry["name"]: _contract(entry) for entry in catalog["tools"]}
        imported = set()
        rows = []
        for revision in await _latest_imports(session, workspace_id, connection_id):
            name = revision.spec["mcp"]["tool_name"]
            imported.add(name)
            contract = remote.get(name)
            changes = _changes(revision.spec, contract) if contract else []
            rows.append(
                {
                    "tool_id": revision.tool_id,
                    "revision_id": revision.id,
                    "remote_tool_name": name,
                    "remote_hash": canonical_json_hash(contract) if contract else None,
                    "status": "MISSING"
                    if contract is None
                    else "CHANGED"
                    if changes
                    else "UNCHANGED",
                    "changed_fields": changes,
                }
            )
        for name in sorted(remote.keys() - imported):
            rows.append(
                {
                    "tool_id": None,
                    "revision_id": None,
                    "remote_tool_name": name,
                    "remote_hash": canonical_json_hash(remote[name]),
                    "status": "NEW",
                    "changed_fields": [],
                }
            )
        return rows

    async def sync_discovered_tools(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        connection_id: UUID,
        *,
        selections: list[tuple[UUID, UUID, str]],
    ) -> list[dict[str, Any]]:
        """Append only reviewed changes. Never rebind agents or edit published snapshots."""
        workspace_id = _require(context, TOOL_EDIT)
        actor = _principal_id(context)
        expected = {tool: (revision, digest) for tool, revision, digest in selections}
        if not 1 <= len(selections) <= 100 or len(expected) != len(selections):
            raise AgentHubError("MCP_SYNC_INVALID", "Select 1-100 distinct tools.", 422)
        state = await _discovery_state(session, workspace_id, connection_id)
        catalog = await self.discover_tools(session, context, connection_id, _operation="sync")
        remote = {entry["name"]: _contract(entry) for entry in catalog["tools"]}
        stale = AgentHubError("MCP_SYNC_CONFLICT", "Refresh the tool comparison and retry.", 409)
        try:
            if state is None or state != await _discovery_state(
                session, workspace_id, connection_id, lock=True
            ):
                raise stale
            # Connection first, then ordered parents. Release can already
            # hold a SHARE lock on a parent while checking the connection.
            # Never wait on that reverse edge or apply a partial selection.
            ids = sorted(expected)
            try:
                await session.execute(
                    select(Tool.id)
                    .where(Tool.workspace_id == workspace_id, Tool.id.in_(ids))
                    .order_by(Tool.id)
                    .with_for_update(nowait=True)
                )
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) == "55P03":
                    raise stale from None
                raise
            heads = await _latest_imports(session, workspace_id, connection_id, ids)
            if len(heads) != len(ids):
                raise stale
            pending = []
            for head in heads:
                if canonical_json_hash(head.spec) != head.spec_hash:
                    raise stale
                binding = head.spec["mcp"]
                contract = remote.get(binding["tool_name"])
                if contract is None or expected[head.tool_id] != (
                    head.id,
                    canonical_json_hash(contract),
                ):
                    raise stale
                if not _changes(head.spec, contract):
                    continue
                spec = validate_executable_tool_spec(
                    validate_tool_spec(
                        {
                            **head.spec,
                            "description": contract["description"],
                            "input_schema": contract["input_schema"],
                            "mcp": {**binding, "output_schema": contract["output_schema"]},
                        }
                    )
                )
                pending.append(
                    ToolRevision(
                        workspace_id=workspace_id,
                        tool_id=head.tool_id,
                        revision_number=head.revision_number + 1,
                        spec=spec,
                        spec_hash=canonical_json_hash(spec),
                        created_by=actor,
                    )
                )
            _audit(session, context, "sync", connection_id, selected=len(ids), changed=len(pending))
            session.add_all(pending)
            await session.flush()
            result = [
                {
                    "tool_id": item.tool_id,
                    "revision_id": item.id,
                    "revision_number": item.revision_number,
                }
                for item in pending
            ]
            await session.commit()
            return result
        except IntegrityError:
            await session.rollback()
            raise stale from None
        except Exception:
            await session.rollback()
            raise

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _safe_projection():
        """The only SELECT the response path may use.

        Listing the columns explicitly, and deriving ``secret_configured`` as a
        boolean in SQL, means the ciphertext is never loaded into an object a
        serializer could reach. The guarantee is structural rather than a rule
        about what to remember to strip.
        """

        return select(
            McpConnection.id,
            McpConnection.workspace_id,
            McpConnection.name,
            McpConnection.endpoint_url,
            McpConnection.auth_type,
            McpConnection.auth_header,
            McpConnection.enabled,
            McpConnection.write_strategy,
            McpConnection.context_policy,
            McpConnection.created_by,
            McpConnection.created_at,
            McpConnection.updated_at,
            McpConnection.secret_ciphertext.is_not(None).label("secret_configured"),
        )

    async def _view(
        self, session: AsyncSession, workspace_id: UUID, connection_id: UUID
    ) -> dict[str, Any]:
        """Re-read a row a write has just authorized.

        Deliberately not routed through :meth:`get_connection`: an operation
        already cleared for administration must not additionally require the
        read permission, or a write could succeed and then report a 403.
        """

        row = await self._safe_row(session, workspace_id, connection_id)
        if row is None:  # pragma: no cover - the row was just written
            _not_found()
        return row

    async def _safe_row(
        self, session: AsyncSession, workspace_id: UUID, connection_id: UUID
    ) -> dict[str, Any] | None:
        result = await session.execute(
            self._safe_projection().where(
                McpConnection.workspace_id == workspace_id,
                McpConnection.id == connection_id,
            )
        )
        row = result.first()
        return dict(row._mapping) if row is not None else None

    async def _locked(
        self, session: AsyncSession, workspace_id: UUID, connection_id: UUID
    ) -> McpConnection:
        connection = await session.scalar(
            select(McpConnection)
            .where(
                McpConnection.id == connection_id,
                McpConnection.workspace_id == workspace_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if connection is None:
            _not_found()
        return connection

    async def _outbound(
        self,
        session: AsyncSession,
        workspace_id: UUID,
        connection_id: UUID,
        context: WorkspaceExecutionContext | None = None,
    ) -> tuple[McpConnectionTarget, str | None]:
        """Resolve a connection into what one outbound call needs, and no more."""

        row = await session.execute(
            select(
                McpConnection.id,
                McpConnection.endpoint_url,
                McpConnection.auth_type,
                McpConnection.auth_header,
                McpConnection.context_policy,
                McpConnection.enabled,
                McpConnection.secret_ciphertext,
            ).where(
                McpConnection.workspace_id == workspace_id,
                McpConnection.id == connection_id,
            )
        )
        record = row.first()
        if record is None:
            _not_found()
        if not record.enabled:
            # Disabled means disabled: no packet leaves for this endpoint.
            raise AgentHubError("MCP_CONNECTION_DISABLED", "The MCP connection is disabled.", 409)
        auth_type = _auth_type(record.auth_type)
        signed = None
        try:
            raw = getattr(record, "context_policy", None)
            if raw is not None:
                signed = signed_headers(
                    McpContextPolicy.model_validate(raw),
                    workspace_id,
                    record.id,
                    record.endpoint_url,
                    context,
                )
        except ValueError:
            raise AgentHubError(
                "MCP_AUTH_POLICY_INVALID", "Context signing is not authorized.", 409
            ) from None
        secret = None
        if auth_type is not McpAuthType.NONE:
            if record.secret_ciphertext is None:
                raise AgentHubError(
                    "MCP_AUTH_NOT_CONFIGURED",
                    "This connection has no credential configured.",
                    409,
                )
            secret = self._decrypt(record.secret_ciphertext)
        target = McpConnectionTarget(
            connection_id=record.id,
            endpoint_url=record.endpoint_url,
            auth_type=auth_type,
            auth_header=getattr(record, "auth_header", None),
            signed_context=signed,
            workspace_id=workspace_id,
        )
        # Only scalar data escapes the management read phase. Release the
        # connection before remote admission (possibly Redis) and MCP I/O.
        # Import/sync acquire a fresh lock and compare the pre-I/O snapshot.
        await session.rollback()
        return target, secret

    def _secret_for(self, auth_type: McpAuthType, secret: str | None) -> str | None:
        supplied = secret if secret is not None and secret.strip() else None
        if auth_type is McpAuthType.NONE:
            if supplied is not None:
                raise AgentHubError(
                    "MCP_AUTH_INVALID",
                    "A secret cannot be supplied when the auth type is NONE.",
                    422,
                )
            return None
        if supplied is None or (
            auth_type is McpAuthType.OAUTH2 and not valid_oauth_token(supplied)
        ):
            raise AgentHubError(
                "MCP_AUTH_INVALID", "Authentication requires a valid non-empty credential.", 422
            )
        return self._encrypt(supplied)

    def _encrypt(self, secret: str) -> str:
        value = secret.strip() if isinstance(secret, str) else secret
        if not value or not secret.isascii() or not secret.isprintable():
            raise AgentHubError(
                "MCP_AUTH_INVALID", "Authentication requires a valid non-empty credential.", 422
            )
        try:
            return self.cipher.encrypt(value)
        except McpSecretError as exc:
            raise AgentHubError(
                "MCP_SECRET_ENCRYPTION_FAILED", "The MCP secret could not be encrypted.", 409
            ) from exc

    def _decrypt(self, ciphertext: str) -> str:
        try:
            return self.cipher.decrypt(ciphertext)
        except McpSecretError as exc:
            raise AgentHubError(
                "MCP_SECRET_DECRYPTION_FAILED", "The MCP secret could not be decrypted.", 409
            ) from exc


__all__ = ["MCP_TOOL_NOT_FOUND", "TOOL_CREATE", "TOOL_EDIT", "McpConnectionService"]
