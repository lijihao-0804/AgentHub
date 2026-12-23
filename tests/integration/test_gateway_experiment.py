"""Generated strings only. No benchmark files, dispatch, model or answer key."""

import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from packages.agent_runtime.publish import AgentPublishService
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.execution_context.models import PrincipalContext
from packages.evaluation.drivers import _case_input_text
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.metrics import evaluate_failure
from packages.evaluation.models import (
    EvaluationDataset,
    EvaluationDatasetItem,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
    PricingSnapshot,
)
from scripts.gateway_experiment import bind
from tests.integration.test_coach_http import TEST_DATABASE_URL, db_factory, migrated_database
from tests.integration.test_m4c_agent_runtime import _seed

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]
_BUILD = "a" * 40


def _rows():
    return [dict(id=f"synthetic-{i}", question=f"合成测试字符串 {i}。") for i in range(60)]


async def _identity(factory, attempts=1):
    async with factory() as session:
        seed = await _seed(session, label=uuid4().hex, model="deepseek-v4.1-flash-1214")
        seed["credential"].provider = "openai-compatible"
        seed["credential"].base_url = "https://synthetic.example.org/v1"
        seed["profile"].capabilities = dict(gateway_adapter="native", max_context_tokens=32768)
        await session.commit()
        actor = str(seed["user"].id)
        workspace = seed["workspace_id"]
        access = await TenantService().get_workspace_access(
            session,
            principal=PrincipalContext(
                user_id=actor, request_id=str(uuid4()), trace_id=str(uuid4())
            ),
            workspace_id=workspace,
        )
        publisher = AgentPublishService(settings=Settings(testing=True))
        agent = await publisher.create_draft(
            session,
            access.context,
            name="Synthetic gateway",
            system_prompt="Synthetic only",
            runtime_config={"memory": {"long_term_memory": False, "thread_history_search": False}},
            model_profile_id=seed["profile"].id,
            model_retry_policy={"max_attempts": attempts},
        )
        version = await publisher.publish(session, access.context, agent.id)
        return dict(
            actor_id=actor,
            workspace_id=str(workspace),
            agent_id=str(agent.id),
            version_id=str(version.id),
            spec_hash=version.resolved_spec_hash,
            admin_password="do-not-return-this",
        )


async def test_synthetic_queue_only(db_factory):
    identity = await _identity(db_factory)
    rows = _rows()
    digest = canonical_json_hash({"synthetic": rows})
    receipt = await bind(db_factory, identity, digest, rows, _BUILD)
    assert receipt["rows_hash"] == canonical_json_hash(rows)
    assert receipt["dataset_status"] == "PUBLISHED" and receipt["experiment_status"] == "READY"
    assert receipt["exposure_index"] == receipt["used_exposures"] == receipt["max_exposures"] == 1
    assert receipt["run_status"] == "QUEUED" and receipt["platform_case_results"] == 0
    serialized = json.dumps(receipt, ensure_ascii=False)
    assert all(
        x not in serialized for x in (identity["admin_password"], "合成测试字符串", "synthetic-0")
    )
    with pytest.raises(ValueError, match="already bound"):
        await bind(db_factory, identity, digest, rows, _BUILD)
    async with db_factory() as session:
        run = await session.get(EvaluationExperimentRun, UUID(receipt["run_id"]))
        assert run.status == "QUEUED" and run.repetitions == 1 and run.split == "HOLDOUT"
        assert run.execution_policy_version_id is not None
        assert run.budget_policy == dict(
            max_concurrency=3, max_wall_seconds=1600, holdout_max_exposures=1
        )
        price = await session.get(PricingSnapshot, UUID(receipt["pricing_snapshot_id"]))
        assert price.input_price_per_1m == price.cached_input_price_per_1m == 2
        assert price.output_price_per_1m == 8 and price.currency == "CNY"
        items = (
            await session.scalars(
                select(EvaluationDatasetItem)
                .where(EvaluationDatasetItem.dataset_version_id == run.dataset_version_id)
                .order_by(EvaluationDatasetItem.ordinal)
            )
        ).all()
        assert len(items) == 60
        for item, row in zip(items, rows, strict=True):
            assert item.category == "FAILURE" and item.split == "HOLDOUT"
            assert item.case_key == row["id"] and _case_input_text(item) == row["question"]
            assert item.expected == {"status": "SUCCEEDED", "failure_code": None}
        for status, ok in [("SUCCEEDED", 1), ("FAILED", 0)]:
            metrics = evaluate_failure(items[0].expected, {"observed_agent_status": status})
            assert set(metrics) == {"task_success"} and metrics["task_success"].value == ok


async def test_refuses_bad_input_pin_and_retry(db_factory):
    rows = _rows()
    identity = await _identity(db_factory, attempts=2)
    for bad in (rows[:-1], rows[:-1] + [rows[0]], rows[:-1] + [dict(rows[-1], answer="forbidden")]):
        with pytest.raises(ValueError):
            await bind(db_factory, identity, "b" * 64, bad, _BUILD)
    with pytest.raises(ValueError, match="pin"):
        await bind(db_factory, dict(identity, spec_hash="0" * 64), "b" * 64, rows, _BUILD)
    with pytest.raises(ValueError, match="single-attempt"):
        await bind(db_factory, identity, "b" * 64, rows, _BUILD)


async def test_exposure_rolls_back_with_queue(db_factory, monkeypatch):
    identity = await _identity(db_factory)
    create_run = ExperimentService.create_run

    async def fail(*args, **kwargs):
        _, index = await create_run(*args, **kwargs)
        assert index == 1
        raise RuntimeError("injected")

    monkeypatch.setattr(ExperimentService, "create_run", fail)
    with pytest.raises(RuntimeError, match="injected"):
        await bind(db_factory, identity, "b" * 64, _rows(), _BUILD)
    async with db_factory() as session:
        for model in (
            EvaluationDataset,
            PricingSnapshot,
            EvaluationExperimentRun,
            EvaluationExperimentHoldoutExposure,
        ):
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(model.workspace_id == UUID(identity["workspace_id"]))
                )
                == 0
            )
