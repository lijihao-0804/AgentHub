"""Workspace-scoped, one-shot approval notifications. Never dispatch an action."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from uuid import UUID

import httpx2
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.models import AgentRun
from packages.approvals.evidence import ApprovalEvidencePort, require_evidence
from packages.approvals.models import Approval
from packages.core.config.settings import Settings
from packages.mcp.security import McpEndpoint, McpTargetError, parse_endpoint_url


@dataclass(frozen=True)
class ApprovalWebhook:
    workspace_id: UUID
    endpoint: McpEndpoint = field(repr=False)
    key: bytes = field(repr=False)
    batch_size: int = 50

    @classmethod
    def from_settings(
        cls, settings: Settings
    ) -> ApprovalWebhook | tuple[ApprovalWebhook, ...] | None:
        if not getattr(settings, "approval_webhook_enabled", False) or settings.testing:
            return None
        size = getattr(settings, "approval_webhook_batch_size", 50)
        if type(size) is not int or not 1 <= size <= 500:
            raise ValueError("Invalid approval webhook batch size.")
        bindings = dict(getattr(settings, "approval_webhooks", {}))
        workspace = getattr(settings, "approval_webhook_workspace_id", None)
        url = getattr(settings, "approval_webhook_url", None)
        secret = getattr(settings, "approval_webhook_secret", None)
        if any(value is not None for value in (workspace, url, secret)):
            if workspace in bindings:
                raise ValueError("Duplicate approval webhook workspace.")
            bindings[workspace] = {"url": url, "secret": secret}
        hooks = []
        for workspace, binding in bindings.items():
            try:
                if not isinstance(workspace, UUID) or set(binding) != {"url", "secret"}:
                    raise ValueError
                raw = binding["url"].get_secret_value()
                key = binding["secret"].get_secret_value().encode()
                endpoint = parse_endpoint_url(raw)
                if (
                    endpoint.scheme == "https"
                    and raw == raw.strip()
                    and not any(c in raw for c in ("?", "#", "@", "\\"))
                    and len(key.strip()) >= 32
                ):
                    hooks.append(cls(workspace, endpoint, key, size))
                    continue
            except (AttributeError, KeyError, McpTargetError, TypeError, ValueError):
                pass
            raise ValueError("Invalid approval webhook configuration.")
        if not hooks:
            raise ValueError("Invalid approval webhook configuration.")
        return hooks[0] if len(hooks) == 1 else tuple(hooks)


async def _send(hook: ApprovalWebhook, body: bytes, event_id: UUID) -> str:
    # Direct transport avoids HTTP client URL logging, proxies, retries, redirects
    # and response buffering. DNS and peer are both verified by the MCP adapter.
    from packages.mcp.client import _Observation, _PinnedAsyncHTTPTransport

    stamp = str(int(time.time()))
    signature = hmac.new(hook.key, stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    request = httpx2.Request(
        "POST",
        hook.endpoint.url,
        content=body,
        headers={
            "Content-Type": "application/json",
            "Idempotency-Key": str(event_id),
            "X-AgentHub-Timestamp": stamp,
            "X-AgentHub-Signature": "sha256=" + signature,
        },
    )
    async with (
        asyncio.timeout(5),
        _PinnedAsyncHTTPTransport(
            hook.endpoint, observation=_Observation(), allow_private_targets=False
        ) as transport,
    ):
        response = await transport.handle_async_request(request)
        try:
            if 200 <= response.status_code < 300:
                return "SENT"
            if response.status_code >= 500 or response.status_code == 408:
                return "UNKNOWN_OUTCOME"
            return "REJECTED"
        finally:
            await response.aclose()


async def _claim(
    factory: async_sessionmaker[AsyncSession], workspace: UUID, evidence: ApprovalEvidencePort
) -> tuple[UUID, bytes] | None:
    async with factory() as session:
        row = await session.scalar(
            select(Approval)
            .join(
                AgentRun,
                (AgentRun.id == Approval.run_id) & (AgentRun.workspace_id == Approval.workspace_id),
            )
            .where(
                Approval.workspace_id == workspace,
                AgentRun.is_evaluation.is_(False),
                AgentRun.created_by == Approval.requested_by,
                AgentRun.status == "WAITING_APPROVAL",
                AgentRun.waiting_approval_id == Approval.id,
                Approval.decision_status == "PENDING",
                Approval.notification_status == "QUEUED",
                or_(Approval.expires_at.is_(None), Approval.expires_at > func.clock_timestamp()),
            )
            .order_by(Approval.created_at, Approval.id)
            .limit(1)
            .with_for_update(of=Approval, skip_locked=True)
        )
        if row is None:
            return None
        # A case can become bound after the original approval was queued.
        scope = await evidence.resolve(
            session, workspace_id=workspace, run_id=row.run_id, actor_id=row.requested_by
        )
        if scope.origin != "API":
            row.notification_status = None
            await session.commit()
            return None
        event_id = row.id
        body = json.dumps(
            {
                "event": "approval.pending",
                "approval_id": str(event_id),
                "workspace_id": str(workspace),
                "run_id": str(row.run_id),
                "expires_at": row.expires_at.isoformat() if row.expires_at else None,
                "required_approvals": row.required_approvals,
            },
            separators=(",", ":"),
        ).encode()
        # Crash or timeout after commit is ambiguous. Never automatically resend.
        row.notification_status = "UNKNOWN_OUTCOME"
        await session.commit()
        return event_id, body


async def deliver_notifications(
    factory: async_sessionmaker[AsyncSession],
    hook: ApprovalWebhook | tuple[ApprovalWebhook, ...],
    *,
    approval_evidence: ApprovalEvidencePort | None = None,
) -> None:
    evidence = require_evidence(approval_evidence)
    hooks = hook if isinstance(hook, tuple) else (hook,)
    for target in hooks:
        await _deliver_workspace(factory, target, evidence)


async def _deliver_workspace(factory, hook: ApprovalWebhook, evidence: ApprovalEvidencePort):
    for _ in range(getattr(hook, "batch_size", 50)):
        claimed = await _claim(factory, hook.workspace_id, evidence)
        if claimed is None:
            break
        event_id, body = claimed
        try:
            outcome = await _send(hook, body, event_id)
        except Exception:
            # Transport exceptions may contain URLs. Keep the durable unknown marker.
            continue
        if outcome == "UNKNOWN_OUTCOME":
            continue
        async with factory() as session:
            await session.execute(
                update(Approval)
                .where(
                    Approval.workspace_id == hook.workspace_id,
                    Approval.id == event_id,
                    Approval.notification_status == "UNKNOWN_OUTCOME",
                )
                .values(notification_status=outcome)
            )
            await session.commit()
