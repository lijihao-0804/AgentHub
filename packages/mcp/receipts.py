"""Read-only MCP receipt protocol for uncertain writes."""

import asyncio
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from uuid import UUID

from jsonschema import Draft202012Validator
from referencing import Registry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.approvals.models import Approval
from packages.approvals.receipt_connector import ReceiptEvidence
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.mcp.client import DispatchState, McpCallStatus, McpClientAdapter
from packages.mcp.production import connection_guard
from packages.mcp.runtime import McpToolExecutor
from packages.mcp.strategy import check_pair, load_revision


async def lookup_receipt(
    executor: McpToolExecutor,
    workspace_id: UUID,
    write_id: UUID,
    key: str,
    *,
    expected_read: UUID | None = None,
    expected_identity: str,
    logical_action_id: str,
) -> tuple[str, str] | None:
    """Query by key. Accept only structured, authoritative, key-bound terminal receipts."""
    async with executor.session_factory() as session:
        write = await load_revision(session, workspace_id, write_id, read=False)
    if write["identity"] != expected_identity or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", key):
        return None
    connection_id = UUID(write["mcp"]["connection_id"])
    target, secret, strategy = await executor._outbound(workspace_id, connection_id)
    read_id = strategy.reconcile_tools.get(write_id)
    if read_id is None or (expected_read is not None and expected_read != read_id):
        return None
    async with executor.session_factory() as session:
        read = await load_revision(session, workspace_id, read_id, read=True)
    check_pair(connection_id, write, read)
    args = {
        "idempotency_key": key,
        "workspace_id": str(workspace_id),
        "logical_action_id": logical_action_id,
    }
    Draft202012Validator(read["input_schema"], registry=Registry()).validate(args)
    qps = getattr(executor.settings, "mcp_connection_qps", 0)
    if qps and not connection_guard(workspace_id, connection_id).admit_rate(
        asyncio.get_running_loop().time(), qps
    ):
        return None
    outcome = await executor.adapter.call_tool(
        target,
        secret,
        tool_name=read["mcp"]["tool_name"],
        arguments=args,
        timeout_seconds=min(5, read["timeout_seconds"]),
        max_result_bytes=executor.settings.mcp_tool_result_max_bytes,
        output_schema=read["mcp"]["output_schema"],
    )
    if (
        outcome.status is not McpCallStatus.OK
        or outcome.dispatch is not DispatchState.DEFINITE_RESPONSE
    ):
        return None
    body = (outcome.data or {}).get("structured_content")
    if (
        not isinstance(body, dict)
        or body.get("found") is not True
        or body.get("authoritative") is not True
        or any(body.get(name) != value for name, value in args.items())
        or body.get("status") not in ("SUCCEEDED", "NOT_EXECUTED")
        or not isinstance(body.get("receipt"), dict)
        or not body["receipt"]
    ):
        return None
    return body["status"], canonical_json_hash(body["receipt"])


class McpReceiptConnector:
    """Resolve an approved, uncertain action in its workspace before any network access."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        settings: Settings | None = None,
        adapter: McpClientAdapter | None = None,
    ):
        self.executor = McpToolExecutor(session_factory, settings=settings, adapter=adapter)

    async def query(
        self, *, workspace_id: UUID, logical_action_id: str, idempotency_key: str
    ) -> ReceiptEvidence:
        receipt = None
        try:
            async with asyncio.timeout(5):
                async with self.executor.session_factory() as session:
                    row = (
                        await session.execute(
                            select(Approval.tool_revision_id, Approval.tool_identity).where(
                                Approval.workspace_id == workspace_id,
                                Approval.logical_action_id == logical_action_id,
                                Approval.idempotency_key == idempotency_key,
                                Approval.decision_status == "APPROVED",
                                Approval.execution_status == "UNKNOWN_OUTCOME",
                            )
                        )
                    ).one_or_none()
                if row and row.tool_revision_id:
                    receipt = await lookup_receipt(
                        self.executor,
                        workspace_id,
                        row.tool_revision_id,
                        idempotency_key,
                        expected_identity=row.tool_identity,
                        logical_action_id=logical_action_id,
                    )
        except Exception:
            receipt = None
        return ReceiptEvidence(
            logical_action_id=logical_action_id,
            idempotency_key=idempotency_key,
            found=receipt is not None,
            external_status=receipt[0] if receipt else "UNKNOWN",
            receipt={"receipt_hash": receipt[1]} if receipt else None,
            source="mcp-receipt",
            retrieved_at=datetime.now(UTC).isoformat(),
            authoritative=receipt is not None,
        )


def build_mcp_receipt_readers(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    workspace_ids: Iterable[UUID],
    settings: Settings | None = None,
    adapter: McpClientAdapter | None = None,
) -> dict[UUID, McpReceiptConnector]:
    """Return the explicit workspace map for configure_receipt_connectors(mcp_readers=...)."""
    connector = McpReceiptConnector(session_factory, settings=settings, adapter=adapter)
    return {workspace_id: connector for workspace_id in workspace_ids}
