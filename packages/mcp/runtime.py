"""Running a published MCP tool, on both sides of the approval boundary.

This is the seam between AgentHub's runtime and a remote server. Everything
that has to touch the database or a credential to make a remote call happen
lives here, so ``ToolRuntime`` and ``ActionRuntime`` stay what they are —
orchestration — and do not grow SQL or ciphers.

The two entry points differ only in what an unanswered call means. A READ that
cannot be completed is simply an error: nothing happened out there, and if
something did, reading it again costs nothing. A WRITE that cannot be confirmed
is never called a failure, because the remote may have acted; it is handed back
as indeterminate and a human is asked to reconcile it.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.config.settings import Settings, get_settings
from packages.core.execution_context.dispatch import check_dispatch
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.mcp.auth import McpContextPolicy, auth_header_name, signed_headers
from packages.mcp.client import (
    MCP_CONNECT_FAILED,
    MCP_CONNECT_TIMEOUT,
    MCP_SERVER_UNAVAILABLE,
    DispatchState,
    McpCallOutcome,
    McpCallStatus,
    McpClientAdapter,
    McpConnectionTarget,
)
from packages.mcp.models import McpAuthType, McpConnection
from packages.mcp.production import admit_connection_rate, connection_guard, production_mcp_adapter
from packages.mcp.responses import business_hint, current_hooks, normalized_hint_text
from packages.mcp.security import McpSecretCipher, McpSecretError
from packages.mcp.strategy import McpWriteStrategy
from packages.tools.actions import ActionExecutionResult
from packages.tools.contracts import (
    ToolDefinition,
    ToolEffect,
    ToolExecutionContext,
    ToolSourceKind,
)
from packages.tools.errors import ToolHandlerError

MCP_CONNECTION_NOT_FOUND = "MCP_CONNECTION_NOT_FOUND"
MCP_CONNECTION_RESOLUTION_FAILED = "MCP_CONNECTION_RESOLUTION_FAILED"
MCP_CONNECTION_DISABLED = "MCP_CONNECTION_DISABLED"
MCP_AUTH_NOT_CONFIGURED = "MCP_AUTH_NOT_CONFIGURED"
MCP_SECRET_DECRYPTION_FAILED = "MCP_SECRET_DECRYPTION_FAILED"
MCP_TOOL_NOT_PUBLISHED = "MCP_TOOL_NOT_PUBLISHED"
LITERATURE_MCP_CONTEXT_AUDIENCE = "literature-mcp"


class McpToolExecutor:
    """Calls one published remote tool on behalf of a workspace."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        settings: Settings | None = None,
        adapter: McpClientAdapter | None = None,
        cipher: McpSecretCipher | None = None,
    ) -> None:
        self.session_factory = session_factory
        self._settings = settings
        self._adapter = adapter
        self._cipher = cipher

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
            return McpSecretCipher.from_settings(self.settings)
        return self._cipher

    async def execute_read(
        self,
        context: ToolExecutionContext,
        definition: ToolDefinition,
        arguments: Mapping[str, Any],
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> dict[str, Any]:
        """Run a READ tool. Shaped as an ordinary tool handler on purpose.

        Arguments have already been checked against the frozen input schema and
        ToolPolicy has already allowed the call; by the time control reaches
        here the only question left is what the server says.
        """

        del session_factory
        outcome, _ = await self._call(context.workspace_context, definition, arguments)
        if outcome.status is McpCallStatus.OK:
            return outcome.data or {}
        # A READ never comes back as "we are not sure". Reading again is free,
        # so an unconfirmed read is just an error the agent can react to.
        hint = ""
        if (
            outcome.status is McpCallStatus.TOOL_ERROR
            and outcome.dispatch is DispatchState.DEFINITE_RESPONSE
            and getattr(self.settings, "mcp_tool_error_hints_enabled", False) is True
        ):
            hint = business_hint(outcome.data)
        raise ToolHandlerError(
            outcome.failure_code or "MCP_TOOL_CALL_FAILED",
            hint or "The remote MCP tool call did not succeed.",
        )

    async def execute_write(
        self,
        context: WorkspaceExecutionContext,
        definition: ToolDefinition,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str,
    ) -> ActionExecutionResult:
        """Dispatch an approved WRITE tool once and classify the answer.

        AgentHub intentionally dispatches the call a single time and never
        retries an uncertain outcome. That is a statement about what this side
        does, not a promise about the remote: no exactly-once guarantee is
        claimed or available here.
        """

        outcome, read_id = await self._call(
            context, definition, arguments, idempotency_key=idempotency_key
        )
        if outcome.status is McpCallStatus.OK:
            return ActionExecutionResult.succeeded(outcome.data or {})
        if (
            outcome.status is McpCallStatus.TOOL_ERROR
            and outcome.dispatch is DispatchState.DEFINITE_RESPONSE
        ):
            return ActionExecutionResult.failed(
                outcome.failure_code or "MCP_TOOL_CALL_FAILED",
                "The remote MCP tool reported a failure.",
            )
        if outcome.dispatch is DispatchState.NOT_DISPATCHED:
            return ActionExecutionResult.failed(
                outcome.failure_code or "MCP_TOOL_CALL_FAILED",
                "The remote MCP tool was not called.",
            )
        return replace(
            ActionExecutionResult.unknown_outcome(outcome.failure_code or "MCP_TOOL_CALL_FAILED"),
            reconcile_revision_id=read_id,
        )

    async def _call(
        self,
        context: WorkspaceExecutionContext,
        definition: ToolDefinition,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> tuple[McpCallOutcome, UUID | None]:
        """Guard each attempt. Only a proven pre-dispatch READ may repeat.

        Every refusal before the adapter is reached is reported as
        NOT_DISPATCHED, which is what makes it safe to fail a WRITE outright:
        no request existed to be half-delivered.
        """

        if definition.source_kind is not ToolSourceKind.MCP or not definition.mcp_tool_name:
            return _not_dispatched(MCP_TOOL_NOT_PUBLISHED), None
        try:
            workspace_id = UUID(str(context.workspace_id))
        except (TypeError, ValueError):
            return _not_dispatched(MCP_CONNECTION_NOT_FOUND), None
        connection_id = definition.mcp_connection_id
        if connection_id is None:
            return _not_dispatched(MCP_CONNECTION_NOT_FOUND), None
        guard = connection_guard(workspace_id, connection_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + definition.timeout_seconds
        for delay in (0.1, 0.2, None):
            refusal_code = guard.enter(loop.time())
            if refusal_code:
                return _not_dispatched(refusal_code), None
            generation, probe = guard.generation, guard.probing
            healthy = None
            admitted = False
            try:
                refusal_code = await admit_connection_rate(
                    self.settings, workspace_id, connection_id, deadline=deadline
                )
                if refusal_code:
                    return _not_dispatched(refusal_code), None
                if loop.time() >= deadline:
                    return _not_dispatched(MCP_CONNECT_TIMEOUT), None
                admitted = True
                outcome, read_id = await self._attempt(
                    workspace_id, context, definition, arguments, idempotency_key, deadline
                )
                transient = outcome.transient_http or outcome.failure_code in (
                    MCP_CONNECT_FAILED,
                    MCP_CONNECT_TIMEOUT,
                )
                if outcome.dispatch is DispatchState.DEFINITE_RESPONSE:
                    healthy = True
                elif transient or outcome.failure_code == MCP_SERVER_UNAVAILABLE:
                    healthy = False
            finally:
                guard.leave(generation, loop.time(), healthy, admitted=admitted)
            if (
                delay is None
                or probe
                or guard.generation != generation
                or idempotency_key is not None
                or getattr(definition, "effect", None) is not ToolEffect.READ
                or outcome.status is not McpCallStatus.FAILED
                or outcome.dispatch is not DispatchState.NOT_DISPATCHED
                or not transient
                or loop.time() + delay >= deadline
            ):
                return outcome, read_id
            await asyncio.sleep(delay)
        raise AssertionError("retry budget exhausted")

    async def _attempt(
        self,
        workspace_id: UUID,
        context: WorkspaceExecutionContext,
        definition: ToolDefinition,
        arguments: Mapping[str, Any],
        idempotency_key: str | None,
        deadline: float,
    ) -> tuple[McpCallOutcome, UUID | None]:
        try:
            async with asyncio.timeout_at(deadline):
                target, secret, strategy = await self._outbound(
                    workspace_id, definition.mcp_connection_id, context
                )
        except _ResolutionRefused as refusal:
            return _not_dispatched(refusal.failure_code), None
        except Exception:
            # Local lookup and credential resolution precede any adapter call.
            # Keep database and credential details out of the action result.
            return _not_dispatched(MCP_CONNECTION_RESOLUTION_FAILED), None

        settings = self.settings
        ctx_headers: dict[str, str] | None = None
        signed = getattr(target, "signed_context", None)
        if signed is not None:
            ctx_headers = dict(signed) or None
        elif (
            target.connection_id == settings.mcp_context_trusted_connection_id
            and settings.mcp_context_trusted_endpoint_url
            and target.endpoint_url == settings.mcp_context_trusted_endpoint_url
        ):
            ctx_secret = (
                os.environ.get("AGENTHUB_MCP_CONTEXT_SECRET", "").strip()
                or os.environ.get("LITERATURE_MCP_CONTEXT_SECRET", "").strip()
            )
            if ctx_secret:
                sig = hmac.new(
                    ctx_secret.encode("utf-8"),
                    f"{LITERATURE_MCP_CONTEXT_AUDIENCE}:{workspace_id}".encode(),
                    hashlib.sha256,
                ).hexdigest()
                ctx_headers = {
                    "X-AgentHub-Workspace-Id": str(workspace_id),
                    "X-AgentHub-Context-Signature": sig,
                }
                profile = getattr(context, "research_profile", None)
                if profile:
                    ctx_headers["X-AgentHub-Research-Profile"] = str(profile)
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return _not_dispatched(MCP_CONNECT_TIMEOUT), None
        call_kwargs: dict[str, Any] = {
            "tool_name": definition.mcp_tool_name,
            "arguments": arguments,
            "timeout_seconds": remaining,
            "max_result_bytes": settings.mcp_tool_result_max_bytes,
            "output_schema": definition.mcp_output_schema,
        }
        if ctx_headers is not None:
            call_kwargs["context_headers"] = ctx_headers
        hooks = current_hooks(workspace_id, getattr(definition, "revision_id", None))
        if hooks:
            call_kwargs["progress_callback"] = hooks.progress_callback
            if hooks.artifact_sink is not None:
                call_kwargs["artifact_sink"] = hooks.artifact_sink
        read_id = None
        if idempotency_key is not None and strategy.forward_idempotency_key:
            if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", idempotency_key):
                return _not_dispatched("MCP_INVALID_IDEMPOTENCY_KEY"), None
            call_kwargs["idempotency_key"] = idempotency_key
            read_id = strategy.reconcile_tools.get(definition.revision_id)
        try:
            await check_dispatch()
            outcome = await self.adapter.call_tool(target, secret, **call_kwargs)
            if outcome.status is McpCallStatus.TOOL_ERROR and outcome.data:
                # A server may echo a bare credential without a recognizable label.
                texts = outcome.data.get("content")
                if isinstance(texts, list) and texts and isinstance(texts[0], str):
                    visible = normalized_hint_text(texts[0])
                    if any(
                        s and (s in texts[0] or normalized_hint_text(s) in visible)
                        for s in (secret, *(ctx_headers or {}).values())
                    ):
                        outcome = replace(outcome, data=None)
            return outcome, read_id
        except Exception:
            if read_id is None:
                raise
            return McpCallOutcome(
                McpCallStatus.INDETERMINATE, DispatchState.MAYBE_DISPATCHED
            ), read_id

    async def _outbound(
        self,
        workspace_id: UUID,
        connection_id: UUID | None,
        context: WorkspaceExecutionContext | None = None,
    ) -> tuple[McpConnectionTarget, str | None, McpWriteStrategy]:
        """Read the connection this run may use, and decrypt its token now.

        The credential is read at the moment of the call rather than frozen at
        publish, so rotating a token takes effect without republishing and a
        revoked one stops working immediately. The contract is immutable; the
        credential is not, and that asymmetry is deliberate.
        """

        if connection_id is None:
            raise _ResolutionRefused(MCP_CONNECTION_NOT_FOUND)
        async with self.session_factory() as session:
            record = (
                await session.execute(
                    select(
                        McpConnection.id,
                        McpConnection.endpoint_url,
                        McpConnection.auth_type,
                        McpConnection.auth_header,
                        McpConnection.context_policy,
                        McpConnection.enabled,
                        McpConnection.write_strategy,
                        McpConnection.secret_ciphertext,
                    ).where(
                        McpConnection.workspace_id == workspace_id,
                        McpConnection.id == connection_id,
                    )
                )
            ).first()
        if record is None:
            raise _ResolutionRefused(MCP_CONNECTION_NOT_FOUND)
        if not record.enabled:
            # Switching a connection off has to stop runs that were published
            # while it was on, or the switch means nothing.
            raise _ResolutionRefused(MCP_CONNECTION_DISABLED)
        auth_type = (
            record.auth_type
            if isinstance(record.auth_type, McpAuthType)
            else McpAuthType(str(record.auth_type))
        )
        secret: str | None = None
        header = getattr(record, "auth_header", None)
        raw_policy = getattr(record, "context_policy", None)
        signed = None
        try:
            auth_header_name(auth_type, header)
            # Only pre-migration rows may use the original literature binding.
            if raw_policy is not None:
                signed = signed_headers(
                    McpContextPolicy.model_validate(raw_policy),
                    workspace_id,
                    record.id,
                    record.endpoint_url,
                    context,
                )
        except ValueError:
            raise _ResolutionRefused("MCP_AUTH_POLICY_INVALID") from None
        if auth_type is not McpAuthType.NONE:
            if record.secret_ciphertext is None:
                raise _ResolutionRefused(MCP_AUTH_NOT_CONFIGURED)
            try:
                secret = self.cipher.decrypt(record.secret_ciphertext)
            except McpSecretError:
                raise _ResolutionRefused(MCP_SECRET_DECRYPTION_FAILED) from None
        return (
            McpConnectionTarget(
                connection_id=record.id,
                endpoint_url=record.endpoint_url,
                auth_type=auth_type,
                auth_header=header,
                signed_context=signed,
                workspace_id=workspace_id,
            ),
            secret,
            McpWriteStrategy.model_validate(getattr(record, "write_strategy", {})),
        )


class McpActionExecutor:
    """One executor for every remote WRITE tool there will ever be.

    Remote tools are data, not code: registering a Python callable per imported
    identity would mean the action registry had to be mutated every time a
    workspace imported something. Dispatch is by source instead, and the
    definition carries which remote tool to call.
    """

    def __init__(self, executor: McpToolExecutor) -> None:
        self.executor = executor

    async def execute(
        self,
        context: WorkspaceExecutionContext,
        definition: ToolDefinition,
        arguments: dict[str, Any],
        *,
        idempotency_key: str,
    ) -> ActionExecutionResult:
        return await self.executor.execute_write(
            context, definition, arguments, idempotency_key=idempotency_key
        )

    async def reconcile_remote(
        self,
        context: WorkspaceExecutionContext,
        definition: ToolDefinition,
        read_id: UUID,
        *,
        idempotency_key: str,
    ) -> ActionExecutionResult:
        from packages.mcp.receipts import lookup_receipt

        receipt = await lookup_receipt(
            self.executor,
            UUID(str(context.workspace_id)),
            definition.revision_id,
            idempotency_key,
            expected_read=read_id,
            expected_identity=definition.identity,
            # ApprovalService assigns the logical action ID as the stable key.
            logical_action_id=idempotency_key,
        )
        if receipt and receipt[0] == "SUCCEEDED":
            return ActionExecutionResult.succeeded({"receipt_hash": receipt[1]})
        return ActionExecutionResult.unknown_outcome()


class _ResolutionRefused(Exception):
    def __init__(self, failure_code: str) -> None:
        super().__init__(failure_code)
        self.failure_code = failure_code


def _not_dispatched(failure_code: str) -> McpCallOutcome:
    return McpCallOutcome(
        McpCallStatus.FAILED, DispatchState.NOT_DISPATCHED, failure_code=failure_code
    )


__all__ = [
    "MCP_AUTH_NOT_CONFIGURED",
    "MCP_CONNECTION_DISABLED",
    "MCP_CONNECTION_NOT_FOUND",
    "MCP_CONNECTION_RESOLUTION_FAILED",
    "MCP_SECRET_DECRYPTION_FAILED",
    "MCP_TOOL_NOT_PUBLISHED",
    "McpActionExecutor",
    "McpToolExecutor",
]
