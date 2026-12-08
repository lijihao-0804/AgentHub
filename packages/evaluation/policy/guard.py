"""Evaluation dispatch guard / policy decision point (V2-1c, D01).

The guard is the PDP: given a TRUSTED run binding (loaded from the DB, never client claims)
it decides ALLOW/DENY for a tool dispatch and persists an append-only decision receipt.
It performs no tool execution; the PEP call sites (V2-1d/e) must call it before dispatching.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.policy.binding import resolve_trusted_context
from packages.evaluation.policy.models import (
    EvaluationDispatchDecision,
    EvaluationDispatchPermit,
    EvaluationExecutionPolicyRevocation,
)
from packages.evaluation.policy.policy import effect_class_for_revision, mode_allows_effect


@dataclass(frozen=True)
class DispatchDecision:
    decision: str
    reason_code: str
    mode: str
    effect_class: str
    policy_version_id: str
    policy_hash: str
    destination_scope_hash: str
    decision_id: str
    decision_hash: str
    permit_id: str | None = None


class EvaluationDispatchGuard:
    """Typed in-process PDP. Rules only narrow RBAC; LIVE/MOCK/REPLAY disabled here."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _is_revoked(self, workspace_id: UUID, policy_version_id: UUID) -> bool:
        row = await self._session.scalar(
            select(EvaluationExecutionPolicyRevocation.id).where(
                EvaluationExecutionPolicyRevocation.workspace_id == workspace_id,
                EvaluationExecutionPolicyRevocation.policy_version_id == policy_version_id,
            )
        )
        return row is not None

    async def decide(
        self,
        *,
        workspace_id: UUID,
        agent_run_id: UUID,
        effect: str | None,
        tool_identity: str | None = None,
        validated_args: Mapping[str, Any] | None = None,
        resolved_destination: Mapping[str, Any] | None = None,
        tool_revision_id: UUID | None = None,
        logical_action_id: UUID | None = None,
        client_claims: Mapping[str, Any] | None = None,
    ) -> DispatchDecision:
        ctx = await resolve_trusted_context(
            self._session,
            workspace_id=workspace_id,
            agent_run_id=agent_run_id,
            client_claims=client_claims,
        )
        policy_version_id = UUID(ctx["policy_version_id"])
        mode = ctx["mode"]
        effect_class = effect_class_for_revision(effect)
        destination_scope_hash = canonical_json_hash(dict(resolved_destination or {}))

        # Load the policy version row for rules / scopes.
        from packages.evaluation.policy.models import (
            EvaluationExecutionPolicyVersion,
            EvaluationRunBinding,
        )

        version = await self._session.scalar(
            select(EvaluationExecutionPolicyVersion).where(
                EvaluationExecutionPolicyVersion.workspace_id == workspace_id,
                EvaluationExecutionPolicyVersion.id == policy_version_id,
            )
        )
        binding_id = UUID(ctx["run_binding_id"])
        if version is not None and (version.limits or {}).get("max_dispatch") is not None:
            # Serialize per-binding dispatch-budget decisions: lock the binding row (not the
            # shared policy version row) so concurrent dispatches on the same run stay atomic
            # without blocking unrelated experiments sharing the same policy version.
            await self._session.scalar(
                select(EvaluationRunBinding.id)
                .where(
                    EvaluationRunBinding.workspace_id == workspace_id,
                    EvaluationRunBinding.id == binding_id,
                )
                .with_for_update()
            )

        decision, reason = "DENY", "default_deny"
        from packages.evaluation.policy.sandbox import validate_destination

        sandbox_violations = validate_destination(dict(resolved_destination or {}), version)
        limit = (version.limits or {}).get("max_dispatch") if version is not None else None
        allowed_so_far = 0
        if limit is not None:
            allowed_so_far = int(
                await self._session.scalar(
                    select(func.count())
                    .select_from(EvaluationDispatchDecision)
                    .where(
                        EvaluationDispatchDecision.workspace_id == workspace_id,
                        EvaluationDispatchDecision.run_binding_id == binding_id,
                        EvaluationDispatchDecision.decision == "ALLOW",
                    )
                )
                or 0
            )
        if await self._is_revoked(workspace_id, policy_version_id):
            reason = "policy_revoked"
        elif "sandbox_target_forbidden" in sandbox_violations:
            reason = "sandbox_target_forbidden"
        elif limit is not None and allowed_so_far >= int(limit):
            reason = "budget_exhausted"
        elif version is not None and (version.tool_rules or {}).get(tool_identity) == "DENY":
            reason = "tool_rule_denied"
        elif effect_class == "UNKNOWN":
            reason = "unknown_effect"
        elif version is not None and (version.effect_allowlist or []) and (
            effect_class not in version.effect_allowlist
        ):
            reason = "effect_not_allowed"
        elif not mode_allows_effect(mode, effect_class):
            reason = f"mode_{mode.lower()}"
        elif mode == "SANDBOX" and not ctx.get("environment_instance_id"):
            reason = "sandbox_environment_missing"
        elif mode == "SANDBOX" and version is not None and version.allowed_resource_scopes:
            scope = (resolved_destination or {}).get("scope")
            if "sandbox_scope_not_allowed" in sandbox_violations or scope not in (
                version.allowed_resource_scopes or []
            ):
                reason = "destination_not_allowed"
            elif sandbox_violations:
                reason = sandbox_violations[0]
            else:
                decision, reason = "ALLOW", "sandbox_scoped_allow"
        elif mode == "SANDBOX" and sandbox_violations:
            reason = sandbox_violations[0]
        elif mode == "READ_ONLY":
            if sandbox_violations:
                reason = sandbox_violations[0]
            else:
                decision, reason = "ALLOW", "read_only_allow"
        elif mode in {"MOCK", "REPLAY", "LIVE"}:
            reason = "mode_not_enabled"
        else:
            decision, reason = "ALLOW", "allowed"

        receipt = EvaluationDispatchDecision(
            workspace_id=workspace_id,
            run_binding_id=UUID(ctx["run_binding_id"]),
            policy_version_id=policy_version_id,
            policy_hash=ctx["policy_hash"],
            mode=mode,
            effect=effect_class,
            decision=decision,
            reason_code=reason,
            destination_scope_hash=destination_scope_hash,
            tool_revision_id=tool_revision_id,
            args_hash=(
                canonical_json_hash(dict(validated_args)) if validated_args else None
            ),
            logical_action_id=logical_action_id,
            lease_fence=ctx["lease_fence"],
            decision_hash="pending",
        )
        receipt.decision_hash = canonical_json_hash(
            {
                "run_binding_id": str(receipt.run_binding_id),
                "policy_version_id": str(policy_version_id),
                "policy_hash": ctx["policy_hash"],
                "mode": mode,
                "effect": effect_class,
                "decision": decision,
                "reason_code": reason,
                "destination_scope_hash": destination_scope_hash,
                "tool_revision_id": str(tool_revision_id) if tool_revision_id else None,
                "args_hash": receipt.args_hash,
                "logical_action_id": str(logical_action_id) if logical_action_id else None,
            }
        )
        self._session.add(receipt)
        await self._session.flush()
        permit_id = None
        if decision == "ALLOW":
            permit = EvaluationDispatchPermit(
                workspace_id=workspace_id,
                run_binding_id=binding_id,
                decision_id=receipt.id,
                permit_hash=canonical_json_hash(
                    {
                        "decision_id": str(receipt.id),
                        "run_binding_id": str(binding_id),
                        "lease_fence": ctx["lease_fence"],
                    }
                ),
                lease_fence=ctx["lease_fence"],
            )
            self._session.add(permit)
            await self._session.flush()
            permit_id = str(permit.id)
        return DispatchDecision(
            decision=decision,
            reason_code=reason,
            mode=mode,
            effect_class=effect_class,
            policy_version_id=str(policy_version_id),
            policy_hash=ctx["policy_hash"],
            destination_scope_hash=destination_scope_hash,
            decision_id=str(receipt.id),
            decision_hash=receipt.decision_hash,
            permit_id=permit_id,
        )


async def consume_dispatch_permit(
    session: AsyncSession,
    *,
    permit_id: UUID,
    lease_fence: int | None = None,
    workspace_id: UUID | None = None,
) -> None:
    """Atomically consume a single-use permit. Replay / stale fence fail closed."""
    permit_query = select(EvaluationDispatchPermit).where(
        EvaluationDispatchPermit.id == permit_id
    )
    if workspace_id is not None:
        permit_query = permit_query.where(
            EvaluationDispatchPermit.workspace_id == workspace_id
        )
    permit = await session.scalar(permit_query)
    if permit is None:
        raise AgentHubError(
            "EVALUATION_DISPATCH_PERMIT_INVALID", "The dispatch permit is invalid.", 409
        )
    if lease_fence is not None and permit.lease_fence != lease_fence:
        raise AgentHubError(
            "EVALUATION_DISPATCH_PERMIT_INVALID", "The dispatch permit fence is stale.", 409
        )
    from packages.evaluation.policy.models import EvaluationRunBinding

    current_binding = await session.scalar(
        select(EvaluationRunBinding).where(
            EvaluationRunBinding.workspace_id == permit.workspace_id,
            EvaluationRunBinding.id == permit.run_binding_id,
        )
    )
    if current_binding is not None and current_binding.lease_fence != permit.lease_fence:
        raise AgentHubError(
            "EVALUATION_DISPATCH_PERMIT_STALE_FENCE",
            "The worker lease fence changed after the permit was issued.",
            409,
        )
    # Revocation race: a permit issued before revocation must not execute afterwards.
    from packages.evaluation.policy.models import (
        EvaluationDispatchDecision,
        EvaluationExecutionPolicyRevocation,
    )

    decision_row = await session.scalar(
        select(EvaluationDispatchDecision).where(
            EvaluationDispatchDecision.workspace_id == permit.workspace_id,
            EvaluationDispatchDecision.id == permit.decision_id,
        )
    )
    if decision_row is not None:
        revoked = await session.scalar(
            select(EvaluationExecutionPolicyRevocation.id).where(
                EvaluationExecutionPolicyRevocation.workspace_id == permit.workspace_id,
                EvaluationExecutionPolicyRevocation.policy_version_id
                == decision_row.policy_version_id,
            )
        )
        if revoked is not None:
            raise AgentHubError(
                "EVALUATION_POLICY_REVOKED",
                "The execution policy was revoked before the permit was consumed.",
                409,
            )
    update_stmt = update(EvaluationDispatchPermit).where(
        EvaluationDispatchPermit.id == permit_id,
        EvaluationDispatchPermit.workspace_id == permit.workspace_id,
        EvaluationDispatchPermit.consumed_at.is_(None),
    )
    result = await session.execute(update_stmt.values(consumed_at=func.now()))
    if result.rowcount != 1:
        raise AgentHubError(
            "EVALUATION_DISPATCH_PERMIT_REPLAY", "The dispatch permit was already used.", 409
        )
