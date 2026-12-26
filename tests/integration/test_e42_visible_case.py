"""Exercise the native QA evidence path in isolated PostgreSQL with no external I/O."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.evaluation_evidence import binding_key, chunk_key
from packages.agent_runtime.models import (
    Agent,
    AgentKnowledgeBinding,
    AgentRun,
    AgentTool,
    RunStep,
    Tool,
    ToolRevision,
)
from packages.agent_runtime.publish import AgentPublishService
from packages.agent_runtime.runtime import AgentRunService
from packages.control_plane.product_control_plane import BUILTIN_TOOL_CATALOG
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver, project_runtime_case
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
    EvaluationMetricResult,
)
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.service import EvaluationDatasetService
from packages.knowledge.contracts import (
    RetrievalResult,
    RetrievalTrace,
    RetrievalTraceStage,
    RetrievedEvidence,
)
from packages.knowledge.models import Document, DocumentChunk
from packages.model_gateway.contracts import ModelResponse, ModelToolCall, ModelUsage
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.tools.audit import SqlAlchemyToolAuditSink
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import ToolRuntime
from tests.integration import test_m7b_experiments as base
from tests.integration.test_m4c_agent_runtime import ScriptedGateway
from tests.support.wiki import seed_wiki

db_factory = base.db_factory
migrated_database = base.migrated_database
pytestmark = base.pytestmark

RECEIPT = "evaluation_visible_evidence"
DIGESTS = "visible_chunk_digests"
RATE = "runtime_complete_evidence_set_rate"
PROVIDER = "e42-offline-fixture"
BUILD = StaticBuildIdentityProvider("4" * 40)


async def _publish(session, owner, kb, profile_id):
    workspace = UUID(owner.workspace_id)
    profile = await session.get(ModelProfile, profile_id)
    credential = await session.get(ProviderCredential, profile.provider_credential_id)
    # Only the newly seeded fixture is touched. Freeze the same synthetic route
    # in the published model, pricing snapshot and scripted gateway responses.
    credential.provider = PROVIDER
    profile.capabilities = {"tool_calling": True, "max_context_tokens": 8192}
    agent = Agent(
        workspace_id=workspace,
        name=f"e42-{uuid4().hex}",
        system_prompt="Compare both retention sources before answering.",
        model_profile_id=profile_id,
        knowledge_binding_mode="LATEST",
        retrieval_config={
            "evidence_projection": "compact_v1",
            "context_budget_bytes": 4096,
            "final_top_k": 2,
        },
    )
    tool = Tool(workspace_id=workspace, name="search_knowledge", enabled=True)
    session.add_all([agent, tool])
    await session.flush()
    spec = deepcopy(BUILTIN_TOOL_CATALOG[tool.name])
    spec.update(identity=tool.name, kind=spec.pop("execution_kind"))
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
    session.add_all(
        [
            AgentTool(
                workspace_id=workspace,
                agent_id=agent.id,
                tool_id=tool.id,
                tool_revision_id=revision.id,
            ),
            AgentKnowledgeBinding(
                workspace_id=workspace,
                agent_id=agent.id,
                knowledge_base_id=kb,
                binding_mode="LATEST",
            ),
        ]
    )
    await session.commit()
    published = await AgentPublishService().publish(session, owner, agent.id)
    return published.id, profile.model


async def _freeze(session, actor, version_id, model, sources):
    item = base._item("retention", split="DEV", ordinal=0, category="KNOWLEDGE_QA")
    item["input"] = {"question": "How much longer is retention in the policy than the glossary?"}
    item["expected"] = {
        "answer": "2 years",
        "citations": ["R00001E1", "R00001E2"],
        "evidence_sets": [[source.chunk_id for source in sources]],
    }
    _, dataset = await base._published_version(session, {"context": actor}, items=[item])
    pricing = await EvaluationDatasetService().create_pricing_snapshot(
        session,
        context=actor,
        name="E42 synthetic",
        provider=PROVIDER,
        model=model,
        currency="USD",
        input_price_per_1m=1,
        output_price_per_1m=2,
        cached_input_price_per_1m=None,
        effective_at=datetime(2026, 1, 1, tzinfo=UTC),
        source_note="Synthetic test prices only.",
    )
    service = ExperimentService(BUILD)
    experiment = await service.create_experiment(
        session,
        context=actor,
        name=f"offline-{uuid4().hex}",
        description=None,
        dataset_version_id=dataset.id,
        split="DEV",
        purpose="DEVELOPMENT",
        # Simulate the declared level required by the projector. This test
        # makes no claim of verified provider execution.
        evidence_level="REAL_PROVIDER",
    )
    keys = {"context": actor, "experiment_id": experiment.id}
    await service.add_variant(
        session,
        **keys,
        label="compact",
        ordinal=0,
        agent_version_id=version_id,
        pricing_snapshot_id=pricing.id,
    )
    await service.finalize_experiment(session, **keys)
    run, _ = await service.create_run(session, **keys)
    return run.id


class _Retriever:
    def __init__(self, sources):
        self.sources = sources
        self.queries = []

    async def retrieve_with_trace(self, context, query):
        self.queries.append(query)
        stage = RetrievalTraceStage(0, ())
        trace = RetrievalTrace(query.knowledge_snapshot_id, stage, stage, stage, stage, 0)
        # Return both even for limit=1. The actual builtin applies its delivery ceiling.
        return RetrievalResult(self.sources, trace)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,expected_rate", [(2, 1), (1, 0)], ids=["complete", "missing-hop"])
async def test_final_model_evidence_reaches_native_qa_metric(db_factory, limit, expected_rate):
    owner, kb, profile_id, _ = await seed_wiki(db_factory)
    actor = base._manager_context({"context": owner})
    async with db_factory() as session:
        version_id, model = await _publish(session, owner, kb, profile_id)
        rows = await session.execute(
            select(DocumentChunk, Document.name)
            .join(Document, Document.id == DocumentChunk.document_id)
            .where(DocumentChunk.knowledge_base_id == kb)
            .order_by(Document.name)
        )
        sources = tuple(
            RetrievedEvidence(
                document_id=str(chunk.document_id),
                document_revision_id=str(chunk.document_revision_id),
                chunk_id=chunk.chunk_id,
                source=name,
                locator=chunk.locator,
                text=chunk.text,
                retrieval_score=1.0 - rank / 10,
                rerank_score=1.0 - rank / 10,
                metadata={"ordinal": chunk.ordinal, "document_name": name},
            )
            for rank, (chunk, name) in enumerate(rows)
        )
        assert len(sources) == 2
        run_id = await _freeze(session, actor, version_id, model, sources)

    call = ModelToolCall("search_knowledge", {"query": "retention", "limit": limit}, "read")
    route = dict(provider=PROVIDER, model=model, usage=ModelUsage(10, 2, 12, cached_tokens=0))
    gateway = ScriptedGateway(
        [
            ModelResponse(content="", tool_calls=(call,), **route),
            ModelResponse(content="2 years", finish_reason="stop", **route),
        ]
    )
    retriever = _Retriever(sources)
    policies = run_policies()
    runtime = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _: gateway,
        tool_runtime=ToolRuntime(
            session_factory=db_factory,
            tool_policy=policies["tool_policy"],
            registry=ToolRegistry(retriever=retriever),
            audit_sink=SqlAlchemyToolAuditSink(db_factory),
        ),
        **policies,
    )

    async def context_factory(_run):
        return actor

    runner = ExperimentRunner(
        db_factory,
        driver=AgentRuntimeEvaluationDriver(runtime, context_factory),
        build_identity_provider=BUILD,
    )
    await runner.execute(
        run_id=run_id, owner="e42-offline", settings=Settings(_env_file=None, testing=True)
    )
    async with db_factory() as session:
        run = await session.get(EvaluationExperimentRun, run_id)
        case = (
            await session.scalars(
                select(EvaluationExperimentCaseResult).filter_by(experiment_run_id=run_id)
            )
        ).one()
        assert run.status == case.status == "SUCCEEDED", (run.failure_code, case.failure_code)
        item = await session.get(EvaluationDatasetItem, case.dataset_item_id)
        variant = await session.get(EvaluationExperimentVariant, case.experiment_variant_id)
        agent = await session.get(AgentRun, case.agent_run_id)
        assert agent.is_evaluation and agent.status == "SUCCEEDED", agent.failure_code
        assert agent.final_output == "2 years"
        assert len(gateway.requests) == 2
        assert len(retriever.queries) == 1
        (snapshot,) = variant.effective_knowledge_snapshots
        assert retriever.queries[0].knowledge_snapshot_id == snapshot["snapshot_id"]
        (tool_message,) = (m for m in gateway.requests[-1].messages if m.role == "tool")
        assert tool_message.name == "search_knowledge"
        view = json.loads(tool_message.content)
        assert view["evidence_format"] == "rag_view_v1"
        assert [r["snippet"] for r in view["results"]] == [s.text for s in sources[:limit]]

        first, last = (
            await session.scalars(
                select(RunStep)
                .filter_by(agent_run_id=agent.id, kind="MODEL")
                .order_by(RunStep.sequence_number)
            )
        ).all()
        assert first.safe_metadata["tool_count"] == 1 and RECEIPT not in first.safe_metadata
        assert last.safe_metadata["tool_count"] == 0
        receipt = last.safe_metadata[RECEIPT]
        assert receipt["schema"] == "visible-v1"
        expected = [chunk_key(run.workspace_id, agent.id, s.chunk_id) for s in sources[:limit]]
        assert [r["chunk"] for r in receipt["items"]] == expected
        assert {r["binding"] for r in receipt["items"]} == {
            binding_key(run.workspace_id, agent.id, kb, snapshot["snapshot_id"])
        }
        assert case.observation[DIGESTS] == expected
        assert case.observation["field_sources"][DIGESTS] == "run_step.model.visible-v1"

        metrics = EvaluationMetricsService()
        await metrics.materialize_metrics(session, context=actor, run_id=run_id)
        result = (
            await session.scalars(
                select(EvaluationMetricResult).filter_by(
                    experiment_run_id=run_id,
                    experiment_variant_id=variant.id,
                    dimension="VARIANT",
                    category="ALL",
                    metric_name=RATE,
                )
            )
        ).one()
        assert (result.status, result.value) == ("AVAILABLE", expected_rate)
        assert (result.numerator, result.denominator, result.sample_count) == (expected_rate, 1, 1)

        if limit == 2:
            # Replay the durable rows with only the final receipt damaged in
            # the identity map. Never commit changes to the step or the case.
            bad = deepcopy(receipt)
            bad["items"][0]["binding"] = binding_key(run.workspace_id, agent.id, kb, uuid4())
            original = last.safe_metadata
            with session.no_autoflush:
                for replacement in ({}, {RECEIPT: bad}):
                    last.safe_metadata = {
                        k: v for k, v in original.items() if k != RECEIPT
                    } | replacement
                    replay = await project_runtime_case(
                        session, run=run, item=item, variant=variant, agent_run=agent
                    )
                    assert DIGESTS not in replay.observation
                    case.observation = replay.observation
                    records = metrics._retrieval_component_records(
                        run.workspace_id, run_id, [(case, item, variant)]
                    )
                    rate = next(r for r in records if r.metric_name == RATE)
                    assert (rate.status, rate.value, rate.sample_count) == (
                        "NOT_AVAILABLE",
                        None,
                        0,
                    )
