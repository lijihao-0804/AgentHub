"""Synthetic admitted messages through the real runtime observation projection."""

import json
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine

from packages.agent_runtime.evaluation_evidence import binding_key, chunk_key, visible_receipt
from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.evaluation.drivers import project_runtime_case
from packages.evaluation.models import EvaluationExperimentCaseResult
from packages.evaluation.reproducibility import frozen_variant_projection, variant_hash
from packages.knowledge.evidence_plan import assemble_evidence_plan
from packages.model_gateway.contracts import ModelMessage

KEY = "evaluation_visible_evidence"
FIELD = "visible_chunk_digests"
pytestmark = pytest.mark.asyncio


def _receipt(agent, frozen):
    messages, registry = [], {}
    for i, entry in enumerate(frozen):
        ref = dict(
            knowledge_base_id=entry["knowledge_base_id"],
            snapshot_id=entry["snapshot_id"],
            document_revision_id=f"private-revision-{i}",
            chunk_id=f"private-chunk-{i}",
        )
        plan = assemble_evidence_plan(
            [dict(ref, snippet="private text")],
            [ref],
            budget=8000,
            estimator=len,
            citation_prefix=f"R{i + 1}E",
        )
        messages.append(
            ModelMessage(
                role="tool",
                name="search_knowledge",
                tool_call_id=str(i),
                content=json.dumps(plan.payload),
            )
        )
        registry.update(plan.registry)
    receipt = visible_receipt(
        messages[::-1], registry, workspace_id=agent.workspace_id, run_id=agent.id
    )
    assert len(receipt["items"]) == 2
    return receipt


@pytest.fixture
def case():
    workspace = uuid4()
    run = NS(
        id=uuid4(),
        created_by=uuid4(),
        workspace_id=workspace,
        experiment_id=uuid4(),
        dataset_version_id=uuid4(),
        split="DEV",
        evidence_level="REAL_PROVIDER",
    )
    item = NS(
        id=uuid4(),
        workspace_id=workspace,
        dataset_version_id=run.dataset_version_id,
        split="DEV",
        category="KNOWLEDGE_QA",
        input={"question": "private question"},
        expected={"citations": ["private-gold"]},
    )
    bases = sorted(str(uuid4()) for _ in range(2))
    frozen = [
        dict(
            knowledge_base_id=kb,
            binding_mode=mode,
            snapshot_id=str(uuid4()),
            snapshot_content_hash=digest(kb),
        )
        for kb, mode in zip(bases, ("PINNED", "LATEST"), strict=True)
    ]
    raw = dict(
        spec_schema_version=2,
        prompt=dict(system_prompt="synthetic", prompt_version=1),
        runtime={},
        model=dict(
            profile_id=str(uuid4()),
            credential_ref=str(uuid4()),
            provider="openai-compatible",
            model="unit-test",
            capabilities={},
            temperature=0,
            max_tokens=64,
            timeout_seconds=20,
        ),
        retrieval=dict(
            knowledge_bindings=[
                dict(
                    knowledge_base_id=bases[0],
                    binding_mode="PINNED",
                    snapshot_id=frozen[0]["snapshot_id"],
                    snapshot_hash=frozen[0]["snapshot_content_hash"],
                ),
                dict(knowledge_base_id=bases[1], binding_mode="LATEST"),
            ]
        ),
    )
    version = NS(
        id=uuid4(),
        workspace_id=workspace,
        resolved_spec=raw,
        resolved_spec_hash=digest(raw),
        spec_schema_version=2,
    )
    variant = NS(
        id=uuid4(),
        workspace_id=workspace,
        experiment_id=run.experiment_id,
        agent_version_id=version.id,
        resolved_spec_hash=version.resolved_spec_hash,
        effective_knowledge_snapshots=frozen,
        effective_wiki_publications=[],
        pricing_snapshot_id=uuid4(),
        pricing_snapshot_hash=digest("price"),
        variant_metadata={},
    )
    variant.variant_hash = variant_hash(**frozen_variant_projection(variant))
    agent = NS(
        id=uuid4(),
        created_by=run.created_by,
        workspace_id=workspace,
        agent_version_id=version.id,
        resolved_spec_hash=version.resolved_spec_hash,
        is_evaluation=True,
        status="SUCCEEDED",
        failure_code=None,
        final_output="private answer",
        input_text=item.input["question"],
        effective_wiki_publications=[],
        effective_knowledge_snapshots=[
            dict(
                knowledge_base_id=b["knowledge_base_id"],
                snapshot_id=b["snapshot_id"],
                snapshot_hash=b["snapshot_content_hash"],
            )
            for b in frozen
        ],
        model_step_count=2,
        tool_call_count=1,
        total_input_tokens=10,
        total_output_tokens=5,
        total_tokens=15,
        total_cached_tokens=0,
        total_cost_amount=None,
        cost_currency=None,
    )
    receipt = _receipt(agent, frozen)

    def step(n, kind, **metadata):
        return NS(
            workspace_id=workspace,
            agent_run_id=agent.id,
            sequence_number=n,
            kind=kind,
            status="SUCCEEDED",
            safe_metadata=dict(
                provider="openai-compatible",
                model="unit-test",
                usage_source="generation",
                **metadata,
            ),
        )

    steps = [
        step(1, "MODEL", model_round=1, tool_count=1),
        step(3, "AUXILIARY_MODEL"),
        step(5, "MODEL", model_round=2, tool_count=0, **{KEY: receipt}),
    ]
    links = [(workspace, agent.id, run.id, variant.id, item.id)]
    return NS(
        run=run,
        item=item,
        variant=variant,
        version=version,
        agent=agent,
        steps=steps,
        meta=steps[-1].safe_metadata,
        receipt=receipt,
        links=links,
    )


async def _project(c):
    async def execute(statement):
        # Exercise both SQL predicates and ambiguity detection without an external DB.
        engine = create_engine("sqlite://")
        table = EvaluationExperimentCaseResult.__tablename__
        with engine.connect() as conn:
            conn.exec_driver_sql(
                f"CREATE TABLE {table} (workspace_id, agent_run_id, experiment_run_id, "
                "experiment_variant_id, dataset_item_id)"
            )
            for link in c.links:
                conn.exec_driver_sql(
                    f"INSERT INTO {table} VALUES (?,?,?,?,?)", tuple(v.hex for v in link)
                )
            rows = conn.execute(statement).all()
        engine.dispose()
        return NS(all=lambda: rows)

    session = NS(
        scalars=AsyncMock(side_effect=[c.steps, [], []]),
        scalar=AsyncMock(return_value=c.version),
        execute=execute,
    )
    result = await project_runtime_case(
        session, run=c.run, variant=c.variant, item=c.item, agent_run=c.agent
    )
    assert "citation_ids" not in result.observation
    assert KEY not in json.dumps(result.observation)
    return result.observation


async def test_only_final_admitted_digests_in_delivery_order(case):
    case.receipt["items"].append(deepcopy(case.receipt["items"][0]))
    original = deepcopy(case.receipt)
    obs = await _project(case)
    assert obs[FIELD] == [
        chunk_key(case.run.workspace_id, case.agent.id, f"private-chunk-{i}") for i in (1, 0)
    ]
    assert obs["field_sources"][FIELD] == "run_step.model.visible-v1"
    assert case.receipt == original
    encoded = json.dumps(obs)
    for text in (
        "private-",
        "private text",
        case.agent.input_text,
        case.agent.final_output,
        str(case.run.workspace_id),
        str(case.variant.agent_version_id),
    ):
        assert text not in encoded
    for ref in case.variant.effective_knowledge_snapshots:
        assert ref["knowledge_base_id"] not in encoded and ref["snapshot_id"] not in encoded
    for entry in original["items"]:
        assert entry["binding"] not in encoded and entry["revision"] not in encoded


async def test_proven_empty_is_distinct_from_missing(case):
    case.meta[KEY] = visible_receipt(
        [], {}, workspace_id=case.run.workspace_id, run_id=case.agent.id
    )
    assert (await _project(case))[FIELD] == []
    del case.meta[KEY]
    assert FIELD not in await _project(case)


async def test_validation_includes_bases_absent_from_the_receipt(case):
    case.receipt["items"] = case.receipt["items"][:1]  # only the frozen LATEST
    case.item.expected = {}
    assert (await _project(case))[FIELD] == [case.receipt["items"][0]["chunk"]]
    # Even a matching run and a recomputed variant cannot override a published pin.
    changed = digest("different content")
    case.variant.effective_knowledge_snapshots[0]["snapshot_content_hash"] = changed
    case.agent.effective_knowledge_snapshots[0]["snapshot_hash"] = changed
    case.variant.variant_hash = variant_hash(**frozen_variant_projection(case.variant))
    assert FIELD not in await _project(case)


@pytest.mark.parametrize(
    "change",
    [
        lambda c: setattr(c.item, "category", "NO_ANSWER"),
        lambda c: setattr(c.agent, "status", "FAILED"),
        lambda c: setattr(c.agent, "failure_code", "partial"),
        lambda c: setattr(c.agent, "final_output", ""),
        lambda c: setattr(c.agent, "is_evaluation", False),
        lambda c: setattr(c.agent, "created_by", uuid4()),
        lambda c: setattr(c.run, "evidence_level", "CONTROLLED_SIMULATION"),
        lambda c: setattr(c.agent, "input_text", "other"),
        lambda c: setattr(c.agent, "workspace_id", uuid4()),
        lambda c: setattr(c.item, "workspace_id", uuid4()),
        lambda c: setattr(c.item, "dataset_version_id", uuid4()),
        lambda c: setattr(c.item, "split", "HOLDOUT"),
        lambda c: setattr(c.variant, "experiment_id", uuid4()),
        lambda c: setattr(c.variant, "workspace_id", uuid4()),
        lambda c: setattr(c.agent, "agent_version_id", uuid4()),
        lambda c: setattr(c.agent, "resolved_spec_hash", digest("other")),
        lambda c: setattr(c.version, "workspace_id", uuid4()),
        lambda c: setattr(c.version, "id", uuid4()),
        lambda c: c.version.resolved_spec["prompt"].update(system_prompt="changed"),
        lambda c: setattr(c.version, "spec_schema_version", 1),
        lambda c: setattr(c.variant, "variant_hash", digest("wrong")),
        lambda c: c.links.clear(),
        lambda c: c.links.append((*c.links[0][:-1], uuid4())),
        lambda c: setattr(c.run, "id", uuid4()),
        lambda c: setattr(c.variant, "id", uuid4()),
        lambda c: setattr(c.item, "id", uuid4()),
        lambda c: c.agent.effective_knowledge_snapshots.pop(),
        lambda c: c.agent.effective_knowledge_snapshots[0].update(snapshot_hash=digest("drift")),
        lambda c: c.agent.effective_knowledge_snapshots[1].update(knowledge_base_id=str(uuid4())),
        lambda c: c.agent.effective_knowledge_snapshots[1].update(snapshot_id=str(uuid4())),
    ],
)
async def test_unbound_execution_never_proves_even_empty(case, change):
    case.receipt["items"].clear()
    change(case)
    assert FIELD not in await _project(case)


@pytest.mark.parametrize(
    "change",
    [
        lambda c: setattr(c.steps[-1], "status", "FAILED"),
        lambda c: setattr(c.steps[-1], "agent_run_id", uuid4()),
        lambda c: setattr(c.steps[-1], "workspace_id", uuid4()),
        lambda c: setattr(c.steps[-1], "sequence_number", 3),
        lambda c: setattr(c.steps[-1], "kind", "AUXILIARY_MODEL"),
        lambda c: setattr(c.agent, "model_step_count", 3),
        lambda c: c.meta.update(tool_count=1),
        lambda c: c.meta.update(tool_count=False),
        lambda c: c.meta.pop("tool_count"),
        lambda c: c.meta.update(usage_source="selector"),
        lambda c: c.meta.pop("usage_source"),
        lambda c: c.meta.update(model_purpose="paper_sentence_selection"),
        lambda c: c.meta.update(paper_sentence_selection_scheduled=True),
        lambda c: c.meta.update(model_round=1),
        lambda c: c.meta.update(inference_origin="MOCK"),
        lambda c: c.meta.update(actor_role="JUDGE"),
        lambda c: c.meta.update(attempt_status="FAILED"),
        lambda c: c.meta.update(provider="fake"),
        lambda c: c.meta.update(model="other"),
        lambda c: c.meta.pop(KEY),
    ],
)
async def test_never_substitute_older_model_or_selector(case, change):
    for step in case.steps[:-1]:
        step.safe_metadata[KEY] = deepcopy(case.receipt)
    change(case)
    assert FIELD not in await _project(case)


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r.update(schema="visible-v2"),
        lambda r: r.update(extra="private"),
        lambda r: r.update(items=None),
        lambda r: r["items"][1].pop("revision"),
        lambda r: r["items"][1].update(raw="private"),
        lambda r: r["items"][1].update(chunk="F" * 64),
        lambda r: r["items"][1].update(binding=digest("unknown")),
        lambda r: r["items"][1].update(revision="a" * 63),
        lambda r: r["items"][1].update(chunk=r["items"][0]["chunk"]),
        lambda r: r["items"][1].update(chunk=r["items"][0]["binding"]),
        lambda r: r["items"][1].update(revision=r["items"][0]["chunk"]),
        lambda r: r["items"][1].update(revision=r["items"][0]["revision"]),
        lambda r: r["items"].append(dict(r["items"][0], revision=digest("conflict"))),
    ],
)
async def test_malformed_or_ambiguous_item_invalidates_whole_receipt(case, change):
    change(case.receipt)
    assert FIELD not in await _project(case)


async def test_foreign_run_binding_does_not_match_even_for_same_snapshot(case):
    b = case.variant.effective_knowledge_snapshots[1]
    case.receipt["items"][0]["binding"] = binding_key(
        case.run.workspace_id, uuid4(), b["knowledge_base_id"], b["snapshot_id"]
    )
    assert FIELD not in await _project(case)
