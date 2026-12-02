"""Budget composition for ordinary support conversations in the pilot workspace."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select

from packages.agent_runtime.frozen import FrozenAgentSpec
from packages.agent_runtime.model_budget_adapter import RunBudgetAttemptAdapter
from packages.agent_runtime.models import Agent, AgentRun, AgentVersion
from packages.agent_runtime.run_budget_ledger import RunBudgetLedger
from packages.agent_runtime.runtime_config import DEFAULT_RUNTIME_LIMITS
from packages.agent_runtime.support_pilot_budget import (
    SUPPORT_PILOT_LIMITS,
    bind_support_pilot_run,
    record_support_pilot_receipt,
)
from packages.core.config.settings import get_settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.case_budget_admission import supports_pilot_tools
from packages.evaluation.case_budget_config import load_case_budget_registry
from packages.evaluation.case_budget_pricing import (
    CaseBudgetPricingError,
    FrozenProviderRoute,
    InteractiveCaseAttemptPriceSource,
)
from packages.model_gateway.pilot_budget_models import SupportPilotBudget, SupportPilotRun
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.threads.models import AgentThread
from packages.tools.runtime import PublishedToolResolver


async def bind_ordinary_support_run(session, run: AgentRun, spec: FrozenAgentSpec | None) -> None:
    if run.thread_id is None:
        # The explicit version endpoint runs without a conversation. Only agents
        # enrolled in the release gate can use that path in this pilot.
        supported_entrypoint = await session.scalar(
            select(Agent.id)
            .join(AgentVersion, AgentVersion.agent_id == Agent.id)
            .where(
                Agent.workspace_id == run.workspace_id,
                AgentVersion.workspace_id == run.workspace_id,
                AgentVersion.id == run.agent_version_id,
                Agent.release_gate_policy_id.is_not(None),
            )
        ) is not None
    else:
        supported_entrypoint = (
            await session.scalar(
                select(AgentThread.kind).where(
                    AgentThread.workspace_id == run.workspace_id,
                    AgentThread.id == run.thread_id,
                )
            )
            == "support"
        )
    memory = (spec.runtime.get("memory") if spec is not None else None) or {}
    summary = (spec.runtime.get("summary_policy") if spec is not None else None) or {}
    if (
        not supported_entrypoint
        or spec is None
        or spec.knowledge_bindings
        or spec.wiki_binding is not None
        or memory.get("long_term_memory")
        or memory.get("thread_history_search")
        or summary.get("enabled")
        or spec.model_plan.fallbacks
        or spec.model_plan.retry_policy.max_attempts != 1
        or spec.model_plan.primary.capabilities.vision
        or spec.model_plan.primary.capabilities.explicit_prompt_cache
    ):
        raise AgentHubError(
            "SUPPORT_PILOT_RUNTIME_UNSUPPORTED",
            "Use an isolated support thread or a gated version with one model and local tools.",
            409,
        )
    tools = await PublishedToolResolver(session).list_definitions(
        workspace_id=run.workspace_id, agent_version_id=run.agent_version_id
    )
    if not supports_pilot_tools(tools):
        raise AgentHubError(
            "SUPPORT_PILOT_TOOLS_UNSUPPORTED",
            "The pilot permits only its local support tools.",
            409,
        )
    pilot = await session.get(SupportPilotBudget, run.workspace_id)
    limit = SUPPORT_PILOT_LIMITS["DEV"]
    if pilot is not None and pilot.metered_basis is not None:
        # This ledger retains gross reservations. The shared stage cap applies to every
        # round and reuses only the difference supported by a receipt.
        limit *= spec.runtime.get("max_steps", DEFAULT_RUNTIME_LIMITS["max_steps"])
    await RunBudgetLedger().create_account(
        session,
        workspace_id=run.workspace_id,
        run_id=run.id,
        currency="CNY",
        limit_amount=limit,
    )
    await bind_support_pilot_run(session, workspace_id=run.workspace_id, run_id=run.id, stage="DEV")


async def ordinary_support_attempt(
    session,
    session_factory,
    *,
    run: AgentRun,
    spec: FrozenAgentSpec,
    model_round: int,
    execution_owner: str | None,
) -> SupportPilotDevAttempt | None:
    binding = await session.get(SupportPilotRun, (run.workspace_id, run.id))
    if binding is None:
        return None
    pilot = await session.get(SupportPilotBudget, run.workspace_id)
    if pilot is None or binding.stage != "DEV" or not execution_owner:
        raise _unavailable()
    primary = spec.model_plan.primary
    try:
        registry = load_case_budget_registry(
            get_settings().evaluation_case_budget_attestations_path
        )
        proof = registry.get(pilot.attestation_id)
        route = FrozenProviderRoute.from_provider_egress(
            provider=primary.provider, model=primary.model, provider_egress=primary.provider_egress
        )
        if (
            proof is None
            or proof.workspace_id != run.workspace_id
            or proof.route != route
            or (pilot.metered_basis is not None and pilot.metered_basis != proof.basis_identity)
        ):
            raise _unavailable()
    except CaseBudgetPricingError:
        raise _unavailable() from None
    attempt_limit = proof.request_evidence.max_attempts_per_episode
    if attempt_limit is not None and model_round > attempt_limit:
        raise ModelAttemptBudgetError(
            "CASE_BUDGET_ATTEMPT_LIMIT", "The DEV Run reached its model request limit."
        )
    return SupportPilotDevAttempt(
        session_factory,
        workspace_id=run.workspace_id,
        run_id=run.id,
        call_identity=f"round-{model_round}",
        execution_owner=execution_owner,
        attestation_id=proof.identity,
        max_input_tokens=proof.request_evidence.max_billable_input_tokens,
        max_output_tokens=proof.request_evidence.max_billable_output_tokens,
        price_source=InteractiveCaseAttemptPriceSource(
            registry, attestation_identity=proof.identity, frozen_route=route
        ),
    )


class SupportPilotDevAttempt(RunBudgetAttemptAdapter):
    supports_pilot_budget = True

    def __init__(
        self, session_factory, *, execution_owner: str, attestation_id: str, max_input_tokens: int,
        max_output_tokens: int, **kwargs,
    ) -> None:
        super().__init__(session_factory, **kwargs)
        self._execution_owner = execution_owner
        self._attestation_id = attestation_id
        self._max_input_tokens = max_input_tokens
        self._max_output_tokens = max_output_tokens
        self._reservation = None

    async def _reservation_evidence(self, session, *, context, operation, **kwargs):
        row = await session.scalar(
            select(AgentRun.id)
            .where(
                AgentRun.workspace_id == self._workspace_id,
                AgentRun.id == self._run_id,
                AgentRun.created_by == UUID(str(context.user_id)),
                AgentRun.status == "RUNNING",
                AgentRun.execution_owner == self._execution_owner,
                AgentRun.execution_lease_expires_at > func.now(),
            )
            .with_for_update()
        )
        if row is None or operation != "generate":
            raise _unavailable()
        return {"pilot_attestation_id": self._attestation_id}

    async def reserve_attempt(self, *args, **kwargs):
        self._reservation = await super().reserve_attempt(*args, **kwargs)
        return self._reservation

    async def record_response(self, response) -> None:
        if self._reservation is None:
            raise _unavailable()
        try:
            async with self._session_factory() as session, session.begin():
                unconfirmed = await record_support_pilot_receipt(
                    session, self._reservation, response,
                    max_input_tokens=self._max_input_tokens,
                    max_output_tokens=self._max_output_tokens,
                )
        except Exception:
            await self.mark_unknown_outcome(self._reservation)
            raise _unavailable() from None
        if unconfirmed:
            await self.mark_unknown_outcome(self._reservation)
            raise _unavailable()


def _unavailable() -> ModelAttemptBudgetError:
    return ModelAttemptBudgetError(
        "SUPPORT_PILOT_BILLING_UNAVAILABLE", "The pilot model hold or billing proof is unavailable."
    )
