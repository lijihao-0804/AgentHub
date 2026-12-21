"""D04: a single publication through the API, both workers and checkpoint resume."""

from copy import deepcopy
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from jsonschema import Draft202012Validator
from sqlalchemy import select

from apps.api.agent_runtime_dependencies import get_production_agent_run_service
from apps.worker.tasks import agent_runs, evaluation
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.models import (
    Agent,
    AgentKnowledgeBinding,
    AgentRun,
    AgentRunEvent,
    AgentTool,
    AgentVersion,
    AgentWikiBinding,
    RunStep,
    Tool,
    ToolRevision,
)
from packages.agent_runtime.publish import AgentPublishService
from packages.approvals import ApprovalDecisionStatus
from packages.approvals.models import Approval
from packages.control_plane.models import OrganizationMembership, WorkspaceMembership
from packages.control_plane.product_control_plane import BUILTIN_TOOL_CATALOG
from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationExperimentCaseResult
from packages.evaluation.runner import ExperimentRunner
from packages.model_gateway.contracts import (
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelToolCall,
    ModelUsage,
)
from packages.model_gateway.models import ModelProfile
from packages.tools.models import Customer
from packages.tools.projections import argument_summary, validate_summary
from packages.tools.runtime import PublishedToolResolver
from tests.integration.test_m7b_experiments import (
    TEST_DATABASE_URL,
    _item,
    _manager_context,
    _pricing,
    _published_version,
    db_factory,
    migrated_database,
    pytestmark,
)
from tests.integration.test_wiki_native_tool import _publish_wiki
from tests.support.wiki import add_source, seed_wiki

__all__ = ["db_factory", "migrated_database", "pytestmark"]

CALC = {"expression": "7 + 5"}
LOOKUP = {"customer_ref": "synthetic-d04", "include_open_tickets": False}


class OfflineGateway:
    """Only replace the external model. Keep the real graph, catalog and tool handlers."""

    def __init__(self, *calls):
        self.calls = calls
        self.requests = []

    async def generate_resolved(self, context, plan, request):
        index = len(self.requests)
        self.requests.append((context, plan, request))
        return ModelResponse(
            content="" if index < len(self.calls) else "Done.",
            provider="fake",
            model="wiki-fake-model",
            usage=ModelUsage(10, 2, 12),
            tool_calls=self.calls[index : index + 1],
        )

    async def stream_resolved(self, context, plan, request):
        response = await self.generate_resolved(context, plan, request)
        yield ModelStreamEvent(event_type=ModelStreamEventType.COMPLETED, response=response)


async def _publish(factory):
    owner, kb, profile_id, _ = await seed_wiki(factory)
    wiki = await _publish_wiki(factory, owner, kb, profile_id)
    workspace = UUID(owner.workspace_id)
    async with factory() as session:
        profile = await session.get(ModelProfile, profile_id)
        profile.capabilities = {
            "tool_calling": True,
            "streaming": True,
            "max_context_tokens": 64000,
        }
        agent = Agent(
            workspace_id=workspace,
            name=f"consumers-{uuid4().hex}",
            system_prompt="Use the published sources.",
            model_profile_id=profile_id,
            knowledge_binding_mode="LATEST",
            retrieval_config={
                "retrieval_strategy": "HYBRID_RERANK",
                "evidence_set_selector": "per_hop_rerank",
                "per_hop_complementary": True,
                "context_budget_bytes": 8192,
                "candidate_top_k": 20,
                "final_top_k": 2,
            },
        )
        session.add(agent)
        await session.flush()
        binding = dict(
            workspace_id=workspace, agent_id=agent.id, knowledge_base_id=kb, binding_mode="LATEST"
        )
        session.add_all(
            [
                AgentKnowledgeBinding(**binding),
                AgentWikiBinding(**binding),
                Customer(
                    workspace_id=workspace, customer_ref=LOOKUP["customer_ref"], name="Synthetic"
                ),
            ]
        )
        revisions = {}
        for name in ("calculator", "query_customer", "search_knowledge", "query_wiki"):
            spec = deepcopy(BUILTIN_TOOL_CATALOG[name])
            spec.update(identity=name, kind=spec.pop("execution_kind"))
            if name == "query_customer":
                spec.update(approval_policy="ALWAYS", risk_level="HIGH")
            tool = Tool(workspace_id=workspace, name=name, enabled=True)
            session.add(tool)
            await session.flush()
            revision = ToolRevision(
                workspace_id=workspace,
                tool_id=tool.id,
                revision_number=1,
                spec=spec,
                spec_hash=canonical_json_hash(spec),
                created_by=UUID(owner.user_id),
            )
            session.add(revision)
            await session.flush()
            session.add(
                AgentTool(
                    workspace_id=workspace,
                    agent_id=agent.id,
                    tool_id=tool.id,
                    tool_revision_id=revision.id,
                )
            )
            revisions[name] = revision
        await session.commit()
        published = await AgentPublishService().publish(session, owner, agent.id)
        version = await session.get(AgentVersion, published.id)
        assert canonical_json_hash(version.resolved_spec) == published.resolved_spec_hash
        assert {
            t["tool_revision_id"]: t["tool_spec_hash"] for t in version.resolved_spec["tools"]
        } == {str(r.id): r.spec_hash for r in revisions.values()}
        assert version.resolved_spec["retrieval"]["knowledge_snapshots"] == []
        assert version.resolved_spec["wiki_binding"] == {
            "schema_version": 1,
            "binding_mode": "LATEST",
            "knowledge_base_id": str(kb),
            "wiki_publication_id": str(wiki.id),
            "publication_hash": wiki.content_hash,
        }
    return owner, kb, version, revisions


async def _freeze_experiment(factory, owner, version, build):
    base = {"context": owner}
    context = _manager_context(base)
    service = ExperimentService(build)
    async with factory() as session:
        _, dataset = await _published_version(
            session,
            base,
            items=[_item("consumer", split="DEV", ordinal=0, category="KNOWLEDGE_QA")],
        )
        price = await _pricing(session, base, model="wiki-fake-model")
        experiment = await service.create_experiment(
            session,
            context=context,
            name=f"consumers-{uuid4().hex}",
            description=None,
            dataset_version_id=dataset.id,
            split="DEV",
            purpose="DEVELOPMENT",
            repetitions=1,
        )
        keys = dict(context=context, experiment_id=experiment.id)
        variant = await service.add_variant(
            session,
            **keys,
            label="candidate",
            ordinal=0,
            agent_version_id=version.id,
            pricing_snapshot_id=price.id,
        )
        await service.finalize_experiment(session, **keys)
        run, _ = await service.create_run(session, **keys)
        assert variant.resolved_spec_hash == version.resolved_spec_hash
        return run, variant


async def _check_run(service, run_id, version, revisions, snapshots, wiki, profile, reads):
    async with service.session_factory() as session:
        run = await session.get(AgentRun, run_id)
        assert run.status == "SUCCEEDED", run.failure_code
        assert (run.agent_version_id, run.resolved_spec_hash) == (
            version.id,
            version.resolved_spec_hash,
        )
        assert run.effective_knowledge_snapshots == snapshots
        assert run.effective_wiki_publications == wiki
        assert run.research_profile == profile
        assert run.physical_read_count == reads
        steps = list(await session.scalars(select(RunStep).filter_by(agent_run_id=run_id)))
        assert sum(s.kind == "PREPARE" for s in steps) == 1
        results = [
            r for s in steps if s.kind == "TOOL_EXECUTE" for r in s.safe_metadata["tool_results"]
        ]
        assert [(r["tool_identity"], r["status"]) for r in results] == [("calculator", "SUCCESS")]
        actions = [
            (r["tool_identity"], r["status"])
            for s in steps
            if s.kind == "ACTION"
            for r in s.safe_metadata["action_results"]
        ]
        assert actions == ([("query_customer", "SUCCEEDED")] if reads == 2 else [])
        search = await PublishedToolResolver(session).resolve(
            workspace_id=run.workspace_id,
            agent_version_id=version.id,
            tool_identity="search_knowledge",
            effective_snapshot_refs=tuple(run.effective_knowledge_snapshots),
            effective_wiki_publications=tuple(run.effective_wiki_publications),
        )
        assert search.snapshot_refs == (
            {
                "snapshot_id": snapshots[0]["snapshot_id"],
                "snapshot_hash": snapshots[0]["snapshot_hash"],
            },
        )
        assert search.retrieval_config["per_hop_complementary"] is True
    adapter = service.checkpoint_adapter
    async with adapter.checkpointer() as saver:
        checkpoint = await saver.aget_tuple(adapter.config_for_run(run.workspace_id, run_id))
    state = checkpoint.checkpoint["channel_values"]
    assert state["effective_knowledge_snapshots"] == snapshots
    assert state["effective_wiki_publications"] == wiki
    assert state["physical_read_count"] == reads
    for name, revision in revisions.items():
        tool = state["tool_definitions"][name]
        assert (tool.identity, tool.revision_id, tool.spec_hash) == (
            name,
            revision.id,
            revision.spec_hash,
        )
        assert tool.input_schema == revision.spec["input_schema"]
        assert tool.wiki_binding == wiki[0]
        if name == "search_knowledge":
            assert tool.retrieval_config["evidence_set_selector"] == "per_hop_rerank"
            assert tool.retrieval_config["per_hop_complementary"] is True
        else:
            assert "per_hop_complementary" not in tool.retrieval_config


def _check_requests(gateway, version, revisions, profile, origin):
    frozen = parse_frozen_agent_spec(version.resolved_spec, workspace_id=version.workspace_id)
    for context, plan, request in gateway.requests:
        assert (context.research_profile, context.execution_origin) == (profile, origin)
        assert plan.primary.id == frozen.model_plan.primary.id
        declarations = {t.name: t for t in request.tools}
        for name, revision in revisions.items():
            assert declarations[name].parameters_json() == canonical_json(
                revision.spec["input_schema"]
            )
        validator = Draft202012Validator(declarations["search_knowledge"].parameters)
        assert validator.is_valid({"query": "x", "limit": 10})
        assert not validator.is_valid({"query": "x", "limit": 11})
        assert not validator.is_valid({"query": "x", "extra": True})


@pytest.mark.asyncio
async def test_single_publication_survives_worker_handoff_resume_and_evaluation(db_factory):
    owner, kb, version, revisions = await _publish(db_factory)
    build = StaticBuildIdentityProvider("4" * 40)
    experiment_run, variant = await _freeze_experiment(db_factory, owner, version, build)
    settings = Settings(
        _env_file=None,
        testing=True,
        environment="test",
        database_url=TEST_DATABASE_URL,
        redis_url="memory://",
        qdrant_url="http://127.0.0.1:1",
        evaluation_case_budget_attestations_path=None,
        summary_deepseek_v41_tokenizer_path=None,
    )
    app = FastAPI()
    app.state.settings = settings
    app.state.db_session_factory = db_factory
    api = get_production_agent_run_service(Request({"type": "http", "app": app}))
    actor = owner.model_copy(update={"research_profile": "biomed"})
    prepared = await api.prepare_stream(
        actor, agent_version_id=version.id, input_text="Run the checks"
    )
    snapshots = prepared.effective_knowledge_snapshots
    wiki = prepared.effective_wiki_publications
    assert prepared.resolved_spec_hash == version.resolved_spec_hash
    assert prepared.research_profile == "biomed"
    assert wiki == variant.effective_wiki_publications
    assert len(snapshots) == len(variant.effective_knowledge_snapshots) == 1
    ref = variant.effective_knowledge_snapshots[0]
    assert snapshots == [
        {
            "knowledge_base_id": str(kb),
            "snapshot_id": ref["snapshot_id"],
            "snapshot_hash": ref["snapshot_content_hash"],
        }
    ]

    calc = ModelToolCall("calculator", CALC, "calc")
    direct = OfflineGateway(calc)
    api.model_gateway_factory = lambda _: direct
    result = await api.run(actor, agent_version_id=version.id, input_text="Direct request")
    assert result.status == "SUCCEEDED", result.failure_code
    assert len(direct.requests) == 2
    _check_requests(direct, version, revisions, "biomed", "API")
    await _check_run(api, result.run_id, version, revisions, snapshots, wiki, "biomed", 1)

    # Prove that resolving LATEST again would change the input before either worker runs.
    await add_source(db_factory, owner, kb, "New source after both freezes.")
    newer = await _publish_wiki(
        db_factory, owner, kb, UUID(version.resolved_spec["model"]["profile_id"])
    )
    assert str(newer.id) != wiki[0]["wiki_publication_id"]
    fresh = await api.prepare_run(
        owner, agent_version_id=version.id, input_text="Check current sources"
    )
    assert fresh.effective_knowledge_snapshots[0]["snapshot_id"] != snapshots[0]["snapshot_id"]
    assert fresh.effective_wiki_publications == wiki
    ordinary = OfflineGateway(calc, ModelToolCall("query_customer", LOOKUP, "lookup"))
    worker = agent_runs._build_service(settings, db_factory)
    worker.model_gateway_factory = lambda _: ordinary
    async with db_factory() as session:
        stored = await session.get(AgentRun, prepared.id)
        context = await agent_runs._authorized_run_context(
            session, principal=owner.organization.principal, run=stored
        )
        session.expunge(stored)
    hub = await worker.open_stream(
        context,
        agent_version_id=stored.agent_version_id,
        input_text=stored.input_text,
        prepared_run=stored,
        detached=True,
    )
    await hub.wait_closed()
    async with db_factory() as session:
        waiting = await session.get(AgentRun, prepared.id)
        assert waiting.status == "WAITING_APPROVAL", waiting.failure_code
        assert waiting.physical_read_count == 1
        approval = await session.get(Approval, waiting.waiting_approval_id)
        assert approval.tool_revision_id == revisions["query_customer"].id
        assert approval.canonical_arguments == LOOKUP
        events = list(
            await session.scalars(
                select(AgentRunEvent.payload)
                .filter_by(agent_run_id=prepared.id, event_type="tool.requested")
                .order_by(AgentRunEvent.sequence)
            )
        )
        assert [validate_summary(e["arguments_summary"]) for e in events] == [
            argument_summary(CALC),
            argument_summary(LOOKUP),
        ]
    await api.approval_service.decide(owner, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    restarted = agent_runs._build_service(settings, db_factory)
    restarted.model_gateway_factory = lambda _: ordinary
    result = await restarted.resume(owner, run_id=prepared.id, approval_id=approval.id)
    assert result.status == "SUCCEEDED", result.failure_code
    assert len(ordinary.requests) == 3
    _check_requests(ordinary, version, revisions, "biomed", "API")
    assert any(
        call.arguments_json() == canonical_json(LOOKUP)
        for message in ordinary.requests[-1][2].messages
        for call in message.tool_calls
    )
    await _check_run(restarted, prepared.id, version, revisions, snapshots, wiki, "biomed", 2)

    router = await evaluation._build_driver(settings, db_factory)
    evaluation_service = router.runtime_driver.agent_run_service
    evaluated = OfflineGateway(calc)
    evaluation_service.model_gateway_factory = lambda _: evaluated
    runner = ExperimentRunner(db_factory, driver=router, build_identity_provider=build)
    await runner.execute(run_id=experiment_run.id, owner="consumer-worker", settings=settings)
    async with db_factory() as session:
        case = (
            await session.scalars(
                select(EvaluationExperimentCaseResult).filter_by(
                    experiment_run_id=experiment_run.id
                )
            )
        ).one()
        assert case.agent_run_id is not None, case.failure_code
    assert len(evaluated.requests) == 2
    _check_requests(evaluated, version, revisions, None, "EVALUATION")
    await _check_run(
        evaluation_service, case.agent_run_id, version, revisions, snapshots, wiki, None, 1
    )

    # A valid version and an already prepared Run cannot preserve a revoked grant.
    async with db_factory.begin() as session:
        organization = UUID(owner.organization.organization_id)
        user = UUID(owner.user_id)
        membership = await session.get(OrganizationMembership, (organization, user))
        membership.role = "MEMBER"
        session.add(
            WorkspaceMembership(
                organization_id=organization,
                workspace_id=version.workspace_id,
                user_id=user,
                role="VIEWER",
            )
        )
    await agent_runs._execute_agent_run(
        settings,
        workspace_id=version.workspace_id,
        run_id=fresh.id,
        request_id="revoked",
        session_factory=db_factory,
    )
    async with db_factory() as session:
        revoked = await session.get(AgentRun, fresh.id)
        assert (revoked.status, revoked.failure_code) == (
            "NEEDS_ATTENTION",
            "RUN_ACTOR_ACCESS_REVOKED",
        )
        assert revoked.physical_read_count == revoked.model_step_count == 0
