"""Celery tasks for durable evaluation execution and reconciliation."""

from __future__ import annotations

import asyncio as asyncio
import logging
import secrets
from contextvars import ContextVar
from dataclasses import replace
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import TimeoutError as PoolTimeout  # noqa: F401 - worker compatibility

from apps.run_policies import run_policies
from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime, worker_gateway_options, worker_quotas
from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals import ApprovalService
from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import EVALUATION_RUN, resolve_permissions
from packages.control_plane.services import TenantService
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import check_dispatch, current_dispatch_fence
from packages.core.execution_context.models import PrincipalContext, WorkspaceExecutionContext
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.build_identity import EnvironmentBuildIdentityProvider
from packages.evaluation.case_budget_config import load_case_budget_registry
from packages.evaluation.case_budget_pricing import (
    BillingAttestationRegistry,
    CaseBudgetPricingError,
)
from packages.evaluation.drivers import retire_bound_wait
from packages.evaluation.environments import ENVIRONMENTS
from packages.evaluation.environments.ops_health import probe as ops_health_probe
from packages.evaluation.execution import (
    EvaluationDriverRouter,
    require_interactive_sandbox,
    require_sandbox_workspace,
)
from packages.evaluation.governance import EvaluationApprovalActorProvider
from packages.evaluation.interactive_driver import InteractiveScenarioDriver
from packages.evaluation.judge import (
    AnswerQualityJudge,
    JudgeEnsemble,
    ModelGatewayJudgeClient,
    judge_ensemble_from_manifest,
    judge_profile_from_manifest,
    judge_profile_to_plan,
)
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
)
from packages.evaluation.prefix_driver import PrefixRegressionDriver
from packages.evaluation.queue import CeleryExperimentRunQueue
from packages.evaluation.runner import (
    AgentRuntimeEvaluationDriver,
    ExperimentRunner,
    _parse_run_execution_policy,
    reconcile_experiment_runs,
)
from packages.evaluation.scenario_driver import ScriptedScenarioDriver, require_scenario_access
from packages.evaluation.scenario_runner import ScenarioEvaluationDriver
from packages.evaluation.tool_adapter import ToolPolicy
from packages.knowledge.composition import (
    onyx_section_selector_from_settings,
    production_retrieval_components,
)
from packages.knowledge.retrieval import RetrievalRanking, SessionScopedKnowledgeRetriever
from packages.mcp.runtime import McpActionExecutor, McpToolExecutor
from packages.model_gateway.contracts import ResolvedModelExecutionPlan
from packages.model_gateway.credentials import ProviderCredentialCipher
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.observability import ProductionTraceSink
from packages.tools.actions import ActionRuntime
from packages.tools.audit import SqlAlchemyToolAuditSink
from packages.tools.models import Customer
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import ToolRuntime


@celery_app.task(
    bind=True,
    name="agenthub.execute_experiment_run",
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def execute_experiment_run(_task, run_id: str) -> None:
    try:
        parsed_run_id = UUID(run_id)
    except ValueError:
        return
    settings = get_settings()
    run_in_worker_runtime(
        lambda factory: _execute_experiment_run(
            parsed_run_id, settings=settings, session_factory=factory
        ),
        settings=settings,
    )


_LEGACY_RANKING = RetrievalRanking()
_retrieval_ranking = ContextVar("evaluation_retrieval_ranking", default=_LEGACY_RANKING)


class WorkerExperimentRunner(ExperimentRunner):
    """Revalidate the actor at preparation, execution and subsequent dispatch fences."""

    async def _prepare_driver(self, *, run, variant, item, case_identity=None):
        # Both a RETRIEVAL case and a Run's search tool use the same retriever.
        # Capture once, then restore the same ranking across the execute fence
        # without mutating shared settings or another concurrent case.
        ranking = RetrievalRanking.from_variant_metadata(getattr(variant, "variant_metadata", {}))
        token = _retrieval_ranking.set(ranking)
        try:
            prepared = await super()._prepare_driver(
                run=run, variant=variant, item=item, case_identity=case_identity
            )
        finally:
            _retrieval_ranking.reset(token)

        async def execute_with_ranking():
            token = _retrieval_ranking.set(ranking)
            try:
                return await prepared.execute()
            finally:
                _retrieval_ranking.reset(token)

        return replace(prepared, execute=execute_with_ranking)

    @staticmethod
    async def _active_case(session, run, case):
        if not run.lease_owner or run.lease_generation is None:
            return None
        if not isinstance(run.created_by, UUID) or case.workspace_id != run.workspace_id:
            raise AgentHubError("FORBIDDEN", "Evaluation identity is unavailable.", 403)
        org, member = OrganizationMembership, WorkspaceMembership
        # Read columns instead of cached ORM objects. An org administrator does
        # not need a workspace seat, but a seat alone never grants org access.
        roles = await session.execute(
            select(org.role, member.role)
            .select_from(EvaluationExperimentRun)
            .join(Workspace, Workspace.id == EvaluationExperimentRun.workspace_id)
            .join(User, User.id == EvaluationExperimentRun.created_by)
            .outerjoin(
                org, (org.organization_id == Workspace.organization_id) & (org.user_id == User.id)
            )
            .outerjoin(
                member,
                (member.organization_id == Workspace.organization_id)
                & (member.workspace_id == Workspace.id)
                & (member.user_id == User.id),
            )
            .where(
                EvaluationExperimentRun.id == run.id,
                Workspace.id == run.workspace_id,
                User.id == run.created_by,
                User.is_active.is_(True),
            )
        )
        seat = roles.one_or_none()
        if seat is not None and seat[0] is None:
            # Match TenantService's hidden-resource response when the creator
            # has lost organization membership, even if a workspace seat remains.
            raise AgentHubError("RESOURCE_NOT_FOUND", "The resource was not found.", 404)
        if seat is None or EVALUATION_RUN not in resolve_permissions(*seat):
            raise AgentHubError("FORBIDDEN", "Evaluation access was revoked.", 403)
        # Permission lookup can itself outlast the lease.
        return await ExperimentRunner._active_case(session, run, case)

    async def recover_inflight_cases(self, session, *, run_id, owner=None, generation=None):
        # Recover only earlier generations. Interactive episodes and scripted
        # conversations have separate turn-level evidence and recovery owners.
        if not owner or generation is None:
            return
        case = EvaluationExperimentCaseResult
        waits = await session.execute(
            select(case.id, case.agent_run_id)
            .join(AgentRun, AgentRun.id == case.agent_run_id)
            .join(EvaluationDatasetItem, EvaluationDatasetItem.id == case.dataset_item_id)
            .where(
                case.experiment_run_id == run_id,
                case.status == "RUNNING",
                case.lease_generation < generation,
                AgentRun.workspace_id == case.workspace_id,
                AgentRun.status == "WAITING_APPROVAL",
                AgentRun.is_evaluation.is_(True),
                EvaluationDatasetItem.workspace_id == case.workspace_id,
                EvaluationDatasetItem.category.not_in(("INTERACTIVE", "MULTI_STEP")),
            )
        )
        for case_id, agent_run_id in waits.all():
            if not await retire_bound_wait(
                session,
                run_id=run_id,
                owner=owner,
                generation=generation,
                case_id=case_id,
                agent_run_id=agent_run_id,
                recovery=True,
            ):
                await session.rollback()
        await super().recover_inflight_cases(
            session, run_id=run_id, owner=owner, generation=generation
        )


async def _execute_experiment_run(run_id: UUID, *, settings=None, session_factory=None) -> None:
    app_settings = settings or get_settings()
    engine = None
    if session_factory is None:
        engine, factory = create_database(app_settings.database_url)
    else:
        factory = session_factory
    try:
        judge = await _build_judge(app_settings, factory, run_id)
        driver = await _build_driver(app_settings, factory, judge=judge)
        trace_sink = ProductionTraceSink()
        await WorkerExperimentRunner(
            factory,
            driver=driver,
            trace_sink=trace_sink,
            build_identity_provider=EnvironmentBuildIdentityProvider(),
        ).execute(
            run_id=run_id,
            owner=secrets.token_urlsafe(24),
            settings=app_settings,
        )
    finally:
        if engine is not None:
            await engine.dispose()


def _production_model_gateway(session, *, settings, trace_sink):
    """Construct the production gateway at the worker's replaceable provider seam."""

    from packages.evaluation.environments.business import trial_adapter

    adapter = trial_adapter()
    return SqlAlchemyModelGateway(
        session,
        **({"adapter": adapter} if adapter is not None else {}),
        credential_cipher=ProviderCredentialCipher.from_settings(settings),
        **worker_gateway_options(settings),
        trace_sink=trace_sink,
    )


async def _current_evaluator(session, context):
    """Re-resolve the original actor without widening a restricted invocation."""
    require_scenario_access(context)
    if not context.user_id:
        raise AgentHubError("FORBIDDEN", "Evaluation identity is unavailable.", 403)
    current = (
        await TenantService().get_workspace_access(
            session,
            principal=context.organization.principal,
            workspace_id=UUID(context.workspace_id),
        )
    ).context
    require_scenario_access(current)
    if (
        current.user_id != context.user_id
        or current.workspace_id != context.workspace_id
        or current.organization.organization_id != context.organization.organization_id
        or not await session.scalar(
            select(User.is_active)
            .where(User.id == UUID(context.user_id))
            .with_for_update(read=True)
        )
    ):
        raise AgentHubError("FORBIDDEN", "Evaluation access was revoked.", 403)
    return current.model_copy(
        update={
            "permissions": context.permissions & current.permissions,
            "execution_origin": context.execution_origin,
        }
    )


class _SessionScopedJudgeClient:
    """Judge transport that opens a short-lived session per call.

    The gateway is session-scoped, and a run can take minutes; holding one session
    open across the whole run just to be able to judge at the end would keep a
    connection idle for the duration.  Credentials stay where they are -- the
    gateway decrypts the ``provider_credentials`` row itself.
    """

    def __init__(
        self,
        factory,
        settings,
        context,
        plan: ResolvedModelExecutionPlan,
        price=None,
        *,
        run_id: UUID | None = None,
    ) -> None:
        self.run_id = run_id
        self.price = price
        self.factory = factory
        self.settings = settings
        self.context = context
        self.plan = plan

    async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        context = self.context
        if self.run_id is not None or isinstance(context, WorkspaceExecutionContext):
            if self.run_id is None or current_dispatch_fence() is None:
                raise AgentHubError("FORBIDDEN", "An active evaluation case is required.", 403)
            async with self.factory() as auth:
                context = await _current_evaluator(auth, context)
                run = EvaluationExperimentRun
                if (
                    await auth.scalar(
                        select(run.id).where(
                            run.id == self.run_id,
                            run.workspace_id == UUID(context.workspace_id),
                            run.created_by == UUID(context.user_id),
                            run.status == "RUNNING",
                        )
                    )
                    is None
                ):
                    raise AgentHubError("FORBIDDEN", "Evaluation identity changed.", 403)
        # This also checks owner/generation after time spent resolving grants.
        # The real gateway repeats the dispatch fence before each transport.
        await check_dispatch()
        async with self.factory() as session:
            gateway = _production_model_gateway(
                session,
                settings=self.settings,
                trace_sink=ProductionTraceSink(),
            )
            from packages.evaluation.judge_billing import meter_gateway

            client = ModelGatewayJudgeClient(
                meter_gateway(gateway, self.price, self.plan), context, self.plan
            )
            return await client.complete(system_prompt=system_prompt, user_prompt=user_prompt)


async def _build_judge(
    settings, factory, run_id: UUID
) -> AnswerQualityJudge | JudgeEnsemble | None:
    """Rebuild the judge this run's experiment was frozen with, if it has one.

    The judge identity comes from the experiment's manifest, not from re-resolving a
    model profile: the profile may have been edited since the experiment was created,
    and an experiment scored by a judge other than the one it was frozen with is not
    the experiment it claims to be.
    """

    async with factory() as session:
        run = await session.scalar(
            select(EvaluationExperimentRun).where(EvaluationExperimentRun.id == run_id)
        )
        if run is None:
            return None
        experiment = await session.scalar(
            select(EvaluationExperiment).where(
                EvaluationExperiment.workspace_id == run.workspace_id,
                EvaluationExperiment.id == run.experiment_id,
            )
        )
        # This runs before the lease claim. Build only from the hashed snapshot.
        # The runner rejects stale or missing bindings under its own lease.
        from packages.evaluation.reproducibility import experiment_spec_hash

        if (
            experiment is None
            or not isinstance(experiment.spec_json, dict)
            or experiment_spec_hash(experiment.spec_json) != run.experiment_spec_hash
        ):
            return None
        manifest = experiment.spec_json.get("evaluator_manifest")
        ensemble = judge_ensemble_from_manifest(manifest)
        profile = None if ensemble is not None else judge_profile_from_manifest(manifest)
        if ensemble is None and profile is None:
            return None
        from packages.evaluation.judge_billing import judge_prices

        prices, _ = await judge_prices(
            session,
            run.workspace_id,
            ensemble.members if ensemble else [profile],
            frozen=manifest.get("judge_pricing"),
        )
        principal = PrincipalContext(
            request_id=f"evaluation:{run.id}",
            trace_id=f"evaluation:{run.id}",
            user_id=str(run.created_by),
        )
        context = (
            await TenantService().get_workspace_access(
                session, principal=principal, workspace_id=run.workspace_id
            )
        ).context
    if ensemble is not None:
        members = [
            AnswerQualityJudge(
                member,
                _SessionScopedJudgeClient(
                    factory,
                    settings,
                    context,
                    judge_profile_to_plan(member, run.workspace_id),
                    price,
                    run_id=run.id,
                ),
            )
            for member, price in zip(ensemble.members, prices, strict=True)
        ]
        return JudgeEnsemble(members, strategy=ensemble.strategy, veto_policy=ensemble.veto_policy)
    client = _SessionScopedJudgeClient(
        factory,
        settings,
        context,
        judge_profile_to_plan(profile, run.workspace_id),
        prices[0],
        run_id=run.id,
    )
    return AnswerQualityJudge(profile, client, scoring_manifest=manifest)


async def _build_driver(
    settings, factory, *, judge: AnswerQualityJudge | JudgeEnsemble | None = None
):
    trace_sink = ProductionTraceSink()
    components = production_retrieval_components(settings)
    retriever = SessionScopedKnowledgeRetriever(
        session_factory=factory,
        components=components,
        ranking_provider=_retrieval_ranking.get,
        trace_sink=trace_sink,
    )
    approval_service = ApprovalService(
        factory, ttl_seconds=settings.approval_ttl_seconds, approval_evidence=ApprovalEvidence()
    )
    approval_actor_provider = EvaluationApprovalActorProvider(factory)
    # An evaluation run executes the same published agent the API does, so it
    # has to be able to reach the same remote tools, under the same governance.
    mcp_executor = McpToolExecutor(factory, settings=settings)
    from apps.agent_run_composition import QuotaRunService, runtime_context_dependencies

    quotas = worker_quotas(settings)
    tool_policy = ToolPolicy()
    service_type = QuotaRunService if quotas is not None else AgentRunService
    service = service_type(
        factory,
        **({"quotas": quotas} if quotas is not None else {}),
        model_gateway_factory=lambda session: _production_model_gateway(
            session,
            settings=settings,
            trace_sink=trace_sink,
        ),
        **run_policies(tool_policy=tool_policy),
        tool_runtime=ToolRuntime(
            tool_policy=tool_policy,
            session_factory=factory,
            registry=ToolRegistry(
                retriever=retriever,
                section_selector=onyx_section_selector_from_settings(settings),
            ),
            audit_sink=SqlAlchemyToolAuditSink(factory),
            trace_sink=trace_sink,
            mcp_handler=mcp_executor.execute_read,
        ),
        trace_sink=trace_sink,
        approval_service=approval_service,
        action_runtime=ActionRuntime(
            tool_policy=tool_policy,
            session_factory=factory,
            mcp_executor=McpActionExecutor(mcp_executor),
        ),
        checkpoint_adapter=LangGraphCheckpointAdapter(settings.database_url),
        # Keep runtime bindings identical to the API, without touching user
        # memory or scheduling extraction and online evaluation from a case.
        **runtime_context_dependencies(settings, factory, components, evaluation=True),
    )

    async def context_factory(run):
        async with factory() as session:
            principal = PrincipalContext(
                request_id=f"evaluation:{run.id}",
                trace_id=f"evaluation:{run.id}",
                user_id=str(run.created_by),
            )
            ctx = (
                await TenantService().get_workspace_access(
                    session,
                    principal=principal,
                    workspace_id=run.workspace_id,
                )
            ).context
        # Legacy policy semantics do not make a leased interactive Run an
        # ordinary API Run. Every turn and resume must present its original
        # executor; runtime governance still verifies the durable case link.
        if getattr(run, "execution_policy_version_id", None) is None:
            if (
                not getattr(run, "lease_owner", None)
                or getattr(run, "lease_generation", None) is None
            ):
                return ctx
            if ctx.user_id != str(run.created_by) or ctx.workspace_id != str(run.workspace_id):
                raise AgentHubError("FORBIDDEN", "Evaluation identity changed.", 403)
            require_scenario_access(ctx)
            await check_dispatch()
        return ctx.model_copy(update={"execution_origin": "EVALUATION"})

    async def scenario_fixture_factory(context):
        require_scenario_access(context)
        require_sandbox_workspace(
            workspace_id=context.workspace_id,
            sandbox_workspace_ids=settings.evaluation_sandbox_workspace_ids,
        )
        async with factory() as session:
            workspace_id = UUID(context.workspace_id)
            await _current_evaluator(session, context)
            await check_dispatch()
            customer = Customer(
                workspace_id=workspace_id,
                customer_ref=uuid4().hex,
                name="fixture",
            )
            session.add(customer)
            await session.commit()
            return customer.id

    def environment_factory(context, item):
        require_interactive_sandbox(
            workspace_id=context.workspace_id,
            environment_ref=item.input.get("environment_ref"),
            sandbox_workspace_ids=settings.evaluation_sandbox_workspace_ids,
        )
        return ENVIRONMENTS.create(
            factory,
            workspace_id=context.workspace_id,
            environment_ref=item.input["environment_ref"],
            sandbox_workspace_ids=settings.evaluation_sandbox_workspace_ids,
        )

    runtime_driver = AgentRuntimeEvaluationDriver(
        service,
        context_factory,
        retriever=retriever,
        approval_context_factory=approval_actor_provider.context_for,
        judge=judge,
    )
    # These cases use isolated customer fixtures or a sandbox environment.
    # Keep them separate from the ordinary runtime evidence in source counts.
    scenarios = ScriptedScenarioDriver(service, driver_kind="controlled")
    try:
        budget_registry = load_case_budget_registry(
            settings.evaluation_case_budget_attestations_path
        )
    except CaseBudgetPricingError:
        # Invalid operator evidence must give capped plans a durable refusal,
        # without preventing unrelated jobs from using this worker.
        logging.getLogger(__name__).error("evaluation_case_budget_configuration_invalid")
        budget_registry = BillingAttestationRegistry.empty()

    def auxiliary_gateway(session):
        return _production_model_gateway(session, settings=settings, trace_sink=trace_sink)

    def auxiliary_budget_blocked(run):
        policy = _parse_run_execution_policy(run.budget_policy, settings=settings)
        return policy.max_cost_amount is not None or policy.max_tokens is not None

    interactive_driver = InteractiveScenarioDriver(
        scenarios,
        context_factory=context_factory,
        environment_factory=environment_factory,
        health_probe=ops_health_probe,
        budget_registry=budget_registry,
        slot_gateway_factory=auxiliary_gateway,
        slot_budget_blocked=auxiliary_budget_blocked,
        simulator_gateway_factory=auxiliary_gateway,
        simulator_budget_blocked=auxiliary_budget_blocked,
        approval_context_factory=approval_actor_provider.context_for,
    )
    prefix_driver = PrefixRegressionDriver(
        factory,
        model_gateway_factory=lambda session: _production_model_gateway(
            session,
            settings=settings,
            trace_sink=trace_sink,
        ),
        context_factory=context_factory,
    )
    scenario_driver = ScenarioEvaluationDriver(
        scenarios,
        context_factory,
        scenario_fixture_factory,
        approval_context_factory=approval_actor_provider.context_for,
    )
    return EvaluationDriverRouter(
        interactive_driver=interactive_driver,
        runtime_driver=runtime_driver,
        prefix_driver=prefix_driver,
        scenario_driver=scenario_driver,
        sandbox_workspace_ids=settings.evaluation_sandbox_workspace_ids,
    )


@celery_app.task(
    bind=True,
    name="agenthub.reconcile_evaluation_runs",
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def reconcile_evaluation_runs(_task) -> None:
    settings = get_settings()
    run_in_worker_runtime(
        lambda factory: _reconcile_evaluation_runs(settings=settings, session_factory=factory),
        settings=settings,
    )


async def _reconcile_evaluation_runs(*, settings=None, session_factory=None) -> None:
    app_settings = settings or get_settings()
    engine = None
    if session_factory is None:
        engine, factory = create_database(app_settings.database_url)
    else:
        factory = session_factory
    try:
        await reconcile_experiment_runs(
            factory,
            queue=CeleryExperimentRunQueue(celery_app),
            settings=app_settings,
        )
    finally:
        if engine is not None:
            await engine.dispose()


__all__ = ["execute_experiment_run", "reconcile_evaluation_runs"]
