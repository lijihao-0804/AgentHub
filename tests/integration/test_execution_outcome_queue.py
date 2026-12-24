"""Real AE6b Celery path, mixed DEV population, deterministic model boundary only."""

import json
from uuid import UUID

import pytest
from sqlalchemy import select

from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.execution_outcomes import evaluate_execution_outcomes
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationMetricResult,
    EvaluationMetricSnapshot,
    InteractiveEpisode,
)
from tests.integration import test_m7c_experiment_runner as pg
from tests.support.ae6b_queue import (
    ApiEvaluation,
    QueueWorker,
    audit_records,
    case_result_observation,
    interactive_case,
    queue_settings,
    seed_queue_agent,
)

db_factory = pg.db_factory
migrated_database = pg.migrated_database
pytestmark = [*pg.pytestmark, pytest.mark.asyncio]

VERSION = "execution-outcome-v1"
RECALL = "verified_execution_recall"
MET = "execution_contract_met"
SUBSEQUENT = "matched_subsequent_success_rate"
SUBJECT = "Controlled AE6b ticket"
# The sandbox assigns each real fixture its case UUID after dataset publication.
# Freeze a deliberately different synthetic identity, never rewrite the target.
OTHER = "AE6B-" + "0" * 32


def _targets(ref):
    return {
        "query_customer": canonical_json_hash({"customer_ref": ref}),
        "create_ticket": canonical_json_hash(
            {"customer_ref": ref, "subject": SUBJECT, "priority": "HIGH"}
        ),
    }


def _contract(ref):
    return {
        "version": VERSION,
        "required": [
            {"tool": tool, "arguments_hash": digest, "turn_index": 1}
            for tool, digest in _targets(ref).items()
        ],
    }


def _redacted(payload):
    raw = json.dumps(payload, ensure_ascii=False)
    for private in (
        "AE6B-",
        SUBJECT,
        "ae6b-create-ticket",
        '"customer_ref"',
        '"subject"',
        '"priority"',
        '"arguments"',
        '"canonical_arguments"',
        '"execution_contract"',
    ):
        assert private not in raw


async def _evidence(api, factory, run_id, result, expected):
    assert result["status"] == "SUCCEEDED" and result["observation"] == {}
    case_id = UUID(result["id"])
    observation = await case_result_observation(
        factory, workspace_id=api.agent.workspace_id, run_id=run_id, case_id=case_id
    )
    async with factory() as session:
        case = await session.get(EvaluationExperimentCaseResult, case_id)
        item = await session.get(EvaluationDatasetItem, case.dataset_item_id)
        assert item.expected == expected
        episode = await session.get(InteractiveEpisode, case_id)
        assert episode.cleanup_status == "TEARDOWN_COMPLETE"
        assert episode.assertion["passed"] and episode.assertion["observed"]["ticket_count"] == 1
        assert episode.observation_hash == canonical_json_hash(episode.observation_envelope)
        original = episode.observation_envelope["observation"]
        assert original["execution_evidence"] == observation["execution_evidence"]
        assert original["executed_calls"] == observation["executed_calls"]
        assert episode.customer_ref == f"AE6B-{case_id.hex}" != OTHER
        targets = _targets(episode.customer_ref)
        approval = (
            await session.scalars(
                select(Approval).where(
                    Approval.workspace_id == api.agent.workspace_id,
                    Approval.run_id == UUID(original["terminal_agent_run_id"]),
                )
            )
        ).one()
        assert approval.requested_by == api.agent.owner_id
        assert approval.decided_by == api.agent.approver_id != api.agent.owner_id
        assert approval.execution_status == "SUCCEEDED" and approval.execution_attempt_count == 1
        assert approval.canonical_args_hash == targets["create_ticket"]

    assert original["interactive_evidence"]["tool_trace_complete"] is True
    assert original["executed_turn_count"] == 2
    first, second = original["turns"]
    assert first["run_id"] != second["run_id"]
    assert first["executed_tool_sequence"] == []
    assert second["executed_tool_sequence"] == list(targets)
    calls = original["executed_calls"]
    assert [(c["identity"], c["arguments_hash"], c["turn_index"]) for c in calls] == [
        (name, digest, 1) for name, digest in targets.items()
    ]
    assert all(c["status"] in {"SUCCESS", "SUCCEEDED"} for c in calls)
    _redacted([calls, original["execution_evidence"]])

    response = await api.client.get(
        api.prefix + f"/experiment-runs/{run_id}/case-results/{case_id}/evidence"
    )
    assert response.status_code == 200
    view = response.json()
    _redacted(view)
    assert view["episode"]["observation_hash"] == episode.observation_hash
    assert [t["agent_run_id"] for t in view["episode"]["turns"]] == [
        first["run_id"],
        second["run_id"],
    ]
    physical = [
        s for s in view["steps"] if s["step_type"] in {"TOOL_EXECUTE", "ACTION"} and s["tool_name"]
    ]
    assert [(s["agent_run_id"], s["tool_name"], s["arguments_hash"]) for s in physical] == [
        (second["run_id"], name, digest) for name, digest in targets.items()
    ]
    if "execution_contract" in expected:
        frozen = evaluate_execution_outcomes(expected, original, category="INTERACTIVE")
        assert frozen[RECALL].value == frozen[MET].value == 0
        # Read-only positive control on the retained envelope. No second job or score write.
        matching = _contract(episode.customer_ref)
        control = evaluate_execution_outcomes({"execution_contract": matching}, original)
        assert control[RECALL].value == control[MET].value == 1
        # The approval and the physical write describe a single execution.
        matching["required"].append(dict(matching["required"][-1]))
        duplicate = evaluate_execution_outcomes({"execution_contract": matching}, original)
        assert (duplicate[RECALL].numerator, duplicate[RECALL].denominator) == (2, 3)
        assert duplicate[MET].value == 0
    else:
        assert evaluate_execution_outcomes(expected, original) == {}
    return targets


async def _metrics(api, factory, run_id):
    path = f"/experiment-runs/{run_id}/metrics"
    initial = await api.post(path)
    read = await api.client.get(api.prefix + path)
    assert read.status_code == 200
    persisted = read.json()
    repeated = await api.post(path)
    for data in (initial, persisted, repeated):
        _redacted(data)
        for field in (
            "snapshot_id",
            "metrics_hash",
            "case_result_set_hash",
            "evaluator_manifest_hash",
        ):
            assert data[field] == initial[field]
        (variant,) = data["variants"].values()
        for group in (variant, data["overall"]):
            assert "causal_recovery_rate" not in group
            assert group["task_success"]["sample_count"] == 2
            assert group["task_success"]["value"] == 1
            for name in (RECALL, MET):
                assert group[name]["value"] == 0
                assert group[name]["status"] == "AVAILABLE"
                assert group[name]["sample_count"] == 1
                assert group[name]["denominator"] == 1
                assert group[name]["evaluator_version"] == VERSION
            assert group[SUBSEQUENT]["status"] == "NOT_APPLICABLE"
            assert group[SUBSEQUENT]["value"] is None
            assert group[SUBSEQUENT]["evaluator_version"] == VERSION
    async with factory() as session:
        snapshot = (
            await session.scalars(
                select(EvaluationMetricSnapshot).where(
                    EvaluationMetricSnapshot.experiment_run_id == UUID(run_id)
                )
            )
        ).one()
        assert str(snapshot.id) == persisted["snapshot_id"]
        assert snapshot.metrics_hash == persisted["metrics_hash"]
        assert (
            canonical_json_hash(snapshot.evaluator_manifest) == persisted["evaluator_manifest_hash"]
        )
        assert (
            snapshot.evaluator_manifest["evaluator_versions"]["execution-outcome-evaluator"]
            == VERSION
        )
        rows = (
            await session.scalars(
                select(EvaluationMetricResult).where(
                    EvaluationMetricResult.experiment_run_id == UUID(run_id),
                    EvaluationMetricResult.dimension == "VARIANT",
                    EvaluationMetricResult.metric_name.in_([RECALL, MET, SUBSEQUENT]),
                )
            )
        ).all()
        assert len(rows) == 3 and {r.metric_name for r in rows} == {RECALL, MET, SUBSEQUENT}
        assert all(r.evaluator_version == VERSION for r in rows)
        _redacted([r.details for r in rows])


async def test_queue_mixed_execution_contract_and_legacy(db_factory, tmp_path):
    settings = queue_settings()
    agent = await seed_queue_agent(db_factory, settings)
    api = ApiEvaluation(db_factory, settings, agent)
    audit = tmp_path / "provider.jsonl"
    worker = QueueWorker(
        settings,
        tmp_path / "worker",
        sandbox_workspaces=[agent.workspace_id],
        audit_path=audit,
        extra_env={"AGENTHUB_BUILD_SHA": "d" * 40},
    )
    try:
        items = [
            interactive_case(
                "CLARIFY",
                ordinal=i,
                assertions={"ticket_count": 1, "min_turns": 2},
                decisions=["APPROVED"],
            )
            for i in range(2)
        ]
        # Legacy first also detects an implementation that inspects only the first item.
        items[1]["expected"]["execution_contract"] = _contract(OTHER)
        await worker.start()
        experiment = await api.experiment(items)
        run_id = (await api.start(experiment["id"]))["id"]
        assert (await api.wait_run(run_id))["status"] == "SUCCEEDED"
        results = await api.results(run_id)
        _redacted(results)
        assert len(results) == 2
        by_key = {r["case_key"]: r for r in results}
        targets = [
            await _evidence(api, db_factory, run_id, by_key[item["case_key"]], item["expected"])
            for item in items
        ]
        assert set(targets[0].values()).isdisjoint(targets[1].values())
        await _metrics(api, db_factory, run_id)
        records = audit_records(audit)
        assert len(records) == 8
        assert all(not r["expected_label_present"] for r in records)
        assert all(not r["fixture_ref_outside_user_before_disclosure"] for r in records)
    finally:
        try:
            await worker.stop()
        finally:
            await api.close()
