"""Exercise frozen vetoes from the HTTP experiment API to a worker and metric evidence."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.app import create_app
from apps.worker.tasks import evaluation as worker
from packages.core.config.settings import Settings
from packages.evaluation.judge import (
    ACTION_HISTORY_RUBRIC,
    CLAIM_VERIFICATION_RUBRIC,
    JUDGE_OBSERVATION_KEY,
    REQUIRED_FACTS_RUBRIC,
    STRICT_ANSWER_QUALITY_RUBRIC,
)
from packages.evaluation.judge_billing import KEY
from packages.evaluation.models import EvaluationExperimentCaseResult
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.service import EvaluationDatasetService
from packages.model_gateway.contracts import ModelResponse, ModelUsage
from tests.integration import test_eval_http_api_e2e_final20 as api

db_factory = api.db_factory
migrated_database = api.migrated_database
pytestmark = api.pytestmark


@pytest.mark.parametrize(
    "rubric,reason",
    [
        (STRICT_ANSWER_QUALITY_RUBRIC, "fabricated_commitment_or_number"),
        (ACTION_HISTORY_RUBRIC, "misstated_action_history"),
        (REQUIRED_FACTS_RUBRIC, "required_fact_failed"),
        (CLAIM_VERIFICATION_RUBRIC, "claim_contradicted"),
    ],
)
async def test_veto_reaches_production_worker_and_frozen_receipt(
    db_factory, monkeypatch, rubric, reason
):
    _, _, _, _, row, calls = await execute_judged_case(db_factory, monkeypatch, rubric, reason)
    verdict = row.observation[JUDGE_OBSERVATION_KEY]
    assert verdict["score"] == 0 and verdict["vetoed"] is True
    assert verdict["veto_triggered"] == [reason]
    if rubric == REQUIRED_FACTS_RUBRIC:
        assert verdict["fact_checks"] == {"step": "MISSING"}
        assert "Check the label." not in json.dumps(row.observation)
    if rubric == CLAIM_VERIFICATION_RUBRIC:
        claims = verdict["claim_result"]["rows"]
        assert [c["truth"]["status"] for c in claims] == ["SUPPORTED", "CONTRADICTED"]
        assert "The label is green." not in json.dumps(verdict)
    assert row.observation[KEY][0]["status"] == "PRICED"
    assert len(calls) == 2


async def execute_judged_case(db_factory, monkeypatch, rubric, reason):
    from unittest.mock import AsyncMock

    from packages.evaluation import contamination

    check = AsyncMock(wraps=contamination.assert_clean_knowledge)
    monkeypatch.setattr(contamination, "assert_clean_knowledge", check)
    settings = Settings(testing=True, environment="test", run_execution_in_worker=False)
    async with db_factory() as session:
        base = await api._seed(session, label=f"veto-{uuid4().hex}")
        ws, user = base["workspace_id"], base["user"].id
        context = api._manager_context(base)
        service = EvaluationDatasetService()
        dataset = await service.create_dataset(session, context=context, name=f"veto-{uuid4().hex}")
        case = api._item("veto", split="DEV", ordinal=0, category="KNOWLEDGE_QA")
        case["source_provenance"]["family_id"] = "private-stationery"
        case["expected"]["open_ended"] = True
        case["expected"]["answer"] = "The marker is blue."
        claim_check = rubric == CLAIM_VERIFICATION_RUBRIC
        if claim_check:
            case["expected"]["answer"] += " The label is green."
        case["input"]["question"] = "What colour is the marker?"
        annotated = rubric == REQUIRED_FACTS_RUBRIC
        if annotated:
            case["expected"]["answer"] += " Check the label."
            case["expected"]["required_facts"] = [
                dict(
                    id="step",
                    statement="Check the label.",
                    polarity="AFFIRM",
                    tense="PRESENT",
                    applicable=True,
                )
            ]
        version = await service.create_version(
            session, context=context, dataset_id=dataset.id, items=[case]
        )
        await service.publish_version(
            session, context=context, dataset_id=dataset.id, version_id=version.id
        )
        price = await api._pricing(session, base)

    app = create_app(settings)
    # Only this process has the scripted judge provider. Deliver the HTTP run here.
    queue = app.state.experiment_run_queue = api._ExperimentQueue()
    app.state.db_session_factory = db_factory
    prefix = f"/api/v1/workspaces/{ws}/evaluation/experiments"
    async with api._client(app, user, settings) as client:
        payload = {
            "name": f"strict-{uuid4().hex}",
            "dataset_version_id": str(version.id),
            "split": "DEV",
            "purpose": "DEVELOPMENT",
            "judge_rubric": rubric.rubric_id,
            "judge_model_profile_id": str(base["profile"].id),
            "judge_pricing_ids": [str(price.id)],
        }
        wrong = ACTION_HISTORY_RUBRIC if annotated else REQUIRED_FACTS_RUBRIC
        rejected = await client.post(prefix, json=dict(payload, judge_rubric=wrong.rubric_id))
        assert rejected.status_code == 409, rejected.text
        assert "EXPERIMENT_EVALUATOR_VERSION_MISMATCH" in rejected.text
        created = await client.post(prefix, json=payload)
        assert created.status_code == 201, created.text
        path = f"{prefix}/{created.json()['id']}"
        variant = await client.post(
            path + "/variants",
            json={
                "agent_version_id": str(base["version"].id),
                "pricing_snapshot_id": str(price.id),
                "label": "candidate",
                "ordinal": 0,
            },
        )
        assert variant.status_code in (200, 201), variant.text
        final = await client.post(path + "/finalize")
        assert final.status_code == 200, final.text
        assert check.await_count == 1
        run = await client.post(path + "/runs", json={})
        assert run.status_code in (200, 201), run.text
        assert check.await_count == 2
        run_id = queue.take(run.json()["id"])

    calls = []

    class Provider:
        async def generate_resolved(self, context, plan, request, **kwargs):
            assert check.await_count >= 3
            calls.append(request)
            is_judge = "fabricated_commitment_or_number" in str(request.messages)
            text = "The marker is blue. Your $999 refund was paid."
            if claim_check:
                text = "The marker is blue. The label is red."
            if annotated:
                assert ("Check the label." in str(request.messages)) == is_judge
                if not is_judge:
                    text = "The marker is blue. Contact worker@example.test."
            if is_judge:
                extra = {}
                if claim_check:
                    extra = {
                        "fact_checks": {},
                        "claims": [
                            {
                                "answer": "The marker is blue.",
                                "truth": dict(
                                    status="SUPPORTED", source=0, quote="The marker is blue."
                                ),
                                "grounding": None,
                            },
                            {
                                "answer": " The label is red.",
                                "truth": dict(
                                    status="CONTRADICTED", source=0, quote="The label is green."
                                ),
                                "grounding": None,
                            },
                        ],
                    }
                text = json.dumps(
                    {
                        **extra,
                        "scores": {d.name: 4 for d in rubric.dimensions},
                        "veto": {
                            v.name: not annotated and v.name == reason for v in rubric.veto_checks
                        },
                        **(
                            {"fact_checks": {"step": "MISSING" if reason else "SATISFIED"}}
                            if annotated
                            else {}
                        ),
                    }
                )
            return ModelResponse(
                text, "fake", plan.primary.model, usage=ModelUsage(10, 5, 15, cached_tokens=0)
            )

    monkeypatch.setattr(worker, "_production_model_gateway", lambda *a, **kw: Provider())
    judge = await worker._build_judge(settings, db_factory, run_id)
    assert judge.rubric == rubric
    driver = await worker._build_driver(settings, db_factory, judge=judge)
    await ExperimentRunner(db_factory, driver=driver).execute(
        run_id=run_id, owner="strict-worker", settings=settings
    )
    async with db_factory() as session:
        row = await session.scalar(
            select(EvaluationExperimentCaseResult).where(
                EvaluationExperimentCaseResult.experiment_run_id == run_id
            )
        )
        assert row.status == "SUCCEEDED", (row.failure_code, len(calls))
        return app, settings, base, run_id, row, calls
