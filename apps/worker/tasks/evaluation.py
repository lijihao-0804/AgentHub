"""Celery tasks for durable evaluation execution and reconciliation."""

from __future__ import annotations

import logging
import secrets
from uuid import UUID, uuid4

from sqlalchemy import select

from apps.run_policies import run_policies
from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime, worker_gateway_options, worker_quotas
from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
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
from packages.core.execution_context.models import PrincipalContext
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.build_identity import EnvironmentBuildIdentityProvider
from packages.evaluation.case_budget_config import load_case_budget_registry
from packages.evaluation.case_budget_pricing import (
    BillingAttestationRegistry,
    CaseBudgetPricingError,
)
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
from packages.evaluation.models import EvaluationExperiment, EvaluationExperimentRun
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
from packages.knowledge.retrieval import SessionScopedKnowledgeRetriever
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


class WorkerExperimentRunner(ExperimentRunner):
    """Revalidate the actor at preparation, execution and subsequent dispatch fences."""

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
            .join(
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
        if seat is None or EVALUATION_RUN not in resolve_permissions(*seat):
            raise AgentHubError("FORBIDDEN", "Evaluation access was revoked.", 403)
        # Permission lookup can itself outlast the lease.
        return await ExperimentRunner._active_case(session, run, case)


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
    ) -> None:
        self.price = price
        self.factory = factory
        self.settings = settings
        self.context = context
        self.plan = plan

    async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        async with self.factory() as session:
            gateway = _production_model_gateway(
                session,
                settings=self.settings,
                trace_sink=ProductionTraceSink(),
            )
            from packages.evaluation.judge_billing import meter_gateway

            client = ModelGatewayJudgeClient(
                meter_gateway(gateway, self.price, self.plan), self.context, self.plan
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
                ),
            )
            for member, price in zip(ensemble.members, prices, strict=True)
        ]
        return JudgeEnsemble(members, strategy=ensemble.strategy, veto_policy=ensemble.veto_policy)
    client = _SessionScopedJudgeClient(
        factory, settings, context, judge_profile_to_plan(profile, run.workspace_id), prices[0]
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
        rrf_k=settings.knowledge_rrf_k,
        min_rerank_score=settings.knowledge_min_rerank_score,
        superseded_rank_penalty=settings.knowledge_superseded_rank_penalty,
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
        # Evaluation identity is execution_origin, not an appended RBAC permission.
        # Historical (pre-policy) experiments keep legacy Runtime semantics; only a run with
        # a frozen ExecutionPolicy is a formal policy-bound evaluation.
        if getattr(run, "execution_policy_version_id", None) is None:
            return ctx
        return ctx.model_copy(update={"execution_origin": "EVALUATION"})

    async def scenario_fixture_factory(context):
        require_scenario_access(context)
        require_sandbox_workspace(
            workspace_id=context.workspace_id,
            sandbox_workspace_ids=settings.evaluation_sandbox_workspace_ids,
        )
        async with factory() as session:
            workspace_id = UUID(context.workspace_id)
            access = await TenantService().get_workspace_access(
                session, principal=context.organization.principal, workspace_id=workspace_id
            )
            require_scenario_access(access.context)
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
