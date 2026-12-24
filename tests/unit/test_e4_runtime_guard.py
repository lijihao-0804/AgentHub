"""Offline STABLE read-path checks on synthetic development rows only."""

from decimal import Decimal
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table, create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from packages.agent_runtime.models import AgentRun
from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.evaluation.closed_diagnostics import diagnose_closed
from packages.evaluation.closed_tasks import closed_receipt_hash, score_closed
from packages.evaluation.models import EvaluationDatasetItem as Item
from packages.evaluation.models import EvaluationExperimentCaseResult as Case
from packages.evaluation.models import EvaluationExperimentRun as Run
from packages.evaluation.models import EvaluationExperimentVariant as Arm
from packages.evaluation.reproducibility import case_execution_key
from scripts import eval4_runtime as runtime
from scripts.eval4_experiment import _items

pytestmark = pytest.mark.asyncio
ARMS = ("baseline", "candidate")
PRICE = Decimal("0.00280000")
USAGE = dict(input_tokens=1000, output_tokens=100, total_tokens=1100, cached_tokens=0)


def _execution(run, arm, item, ref, trial, model):
    answer = canonical_json(dict(ref["expected"], evidence_ids=ref["evidence_sets"][0]))
    agent = AgentRun(
        id=uuid4(),
        workspace_id=run.workspace_id,
        created_by=run.created_by,
        is_evaluation=True,
        agent_version_id=arm.agent_version_id,
        resolved_spec_hash=arm.resolved_spec_hash,
        input_text=item.input["question"],
        status="SUCCEEDED",
        final_output=answer,
        model_step_count=1,
        tool_call_count=0,
        total_input_tokens=1000,
        total_output_tokens=100,
        total_tokens=1100,
        total_cached_tokens=0,
        total_cost_amount=PRICE,
        cost_currency="CNY",
    )
    obs = dict(
        driver_kind="runtime",
        category="KNOWLEDGE_QA",
        status="SUCCEEDED",
        observed_agent_status="SUCCEEDED",
        terminal_status="SUCCEEDED",
        agent_run_id=str(agent.id),
        variant_hash=arm.variant_hash,
        output_hash=canonical_json_hash(answer),
        answer_hash=canonical_json_hash(answer),
        field_sources={"closed_evidence": "agent_run.final_output"},
        closed_evidence=score_closed(answer, ref),
        closed_diagnostics=diagnose_closed(answer, ref),
        cost_status="KNOWN",
        model_step_count=1,
        tool_call_count=0,
        model_attempt_collection_complete=True,
        aggregate_billing_complete=True,
        aggregate_tokens_complete=True,
        model_attempts=[
            dict(
                source="generation",
                provider="deepseek",
                model=model,
                attempt_status="SUCCEEDED",
                cost_status="KNOWN",
                **USAGE,
            )
        ],
    )
    obs["closed_evidence_hash"] = closed_receipt_hash(item.expected, obs)
    case = Case(
        id=uuid4(),
        workspace_id=run.workspace_id,
        experiment_run_id=run.id,
        experiment_variant_id=arm.id,
        dataset_item_id=item.id,
        agent_run_id=agent.id,
        case_execution_key=case_execution_key(run.id, arm.id, item.id, trial),
        repetition_index=trial,
        status="SUCCEEDED",
        observed_agent_status="SUCCEEDED",
        latency_ms=500,
        observation=obs,
        cost_amount=PRICE,
        cost_currency="CNY",
        **USAGE,
    )
    return case, agent


def _batch(method=runtime.STABLE):
    plan, refs = [], []
    for i, domain in enumerate(("ops", "education"), 1):
        key = f"unit-{i}"
        plan.append(
            dict(
                id=key,
                family_id=f"group-{i}",
                domain=domain,
                split="base",
                prompt=f"合成记录 R{i} 有 {i} 项。按记录报告数量。",
            )
        )
        refs.append(
            dict(
                id=key,
                evidence_sets=[[f"R{i}"]],
                forbidden_decisions=[],
                expected=dict(
                    decision="answer",
                    values={"n": i},
                    unit="项",
                    status="已记",
                    conclusion="可核",
                ),
            )
        )
    prepared, digest = runtime.prepare_cases(plan, refs, method=method, development=True)
    workspace, owner, price = uuid4(), uuid4(), uuid4()
    run = Run(
        id=uuid4(),
        workspace_id=workspace,
        created_by=owner,
        experiment_id=uuid4(),
        dataset_version_id=uuid4(),
        split="DEV",
        purpose="DEVELOPMENT",
        status="SUCCEEDED",
        repetitions=3,
        budget_policy=runtime.stability_budget(development=True)
        if method in runtime.STABILITY_METHODS
        else {},
    )
    items = [
        Item(id=uuid4(), workspace_id=workspace, dataset_version_id=run.dataset_version_id, **row)
        for row in _items(prepared, "DEV", method_hash=digest)
    ]
    arms = [
        Arm(
            id=uuid4(),
            workspace_id=workspace,
            experiment_id=run.experiment_id,
            label=label,
            ordinal=i,
            variant_metadata={"method_hash": digest},
            variant_hash=canonical_json_hash(label),
            agent_version_id=uuid4(),
            resolved_spec_hash=canonical_json_hash({"fixture": label}),
            pricing_snapshot_id=price,
            pricing_snapshot_hash=canonical_json_hash(str(price)),
        )
        for i, label in enumerate(ARMS)
    ]
    model = runtime.method_config(method).get("model", "fixture")
    cases, agents = [], []
    for i, arm, trial in product(range(len(items)), arms, range(3)):
        case, agent = _execution(run, arm, items[i], refs[i], trial, model)
        cases.append(case)
        agents.append(agent)
    return SimpleNamespace(
        context=SimpleNamespace(workspace_id=str(workspace), user_id=str(owner)),
        run=run,
        items=items,
        arms=arms,
        cases=cases,
        agents=agents,
        plan=plan,
        refs=refs,
        method=method,
    )


@pytest.fixture
def batch():
    return _batch()


async def _read(b):
    # Exercise the real joins, including rows filtered away by a bad foreign key.
    # Deliberately omit write-side constraints so inconsistent projections can be injected.
    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.connect() as conn, Session(conn) as db:
            for model, records in (
                (Run, [b.run]),
                (Arm, b.arms),
                (Item, b.items),
                (Case, b.cases),
                (AgentRun, b.agents),
            ):
                table = Table(
                    model.__tablename__,
                    MetaData(),
                    *(
                        Column(c.name, JSON if isinstance(c.type, JSONB) else c.type)
                        for c in model.__table__.columns
                    ),
                )
                table.create(conn)
                if records:
                    conn.execute(
                        table.insert(),
                        [{c.name: getattr(row, c.name) for c in table.columns} for row in records],
                    )
            conn.exec_driver_sql("PRAGMA query_only=ON")
            reader = SimpleNamespace(
                scalar=AsyncMock(side_effect=db.scalar),
                execute=AsyncMock(side_effect=db.execute),
                scalars=AsyncMock(side_effect=db.scalars),
            )
            return await runtime._project(
                reader,
                b.context,
                b.run.id,
                b.plan,
                b.refs,
                method=b.method,
                development=True,
            )
    finally:
        engine.dispose()


def _index(b, rows):
    planned = set(product((task["id"] for task in b.plan), ARMS, range(3)))
    index = {(r["id"], r["arm"], r["trial"]): r for r in rows}
    assert len(rows) == len(index) and set(index) == planned
    return index


async def _guard_gap(b, *, trials=(0,), items=("unit-1",), arms=("baseline",)):
    try:
        rows = await _read(b)
    except (PermissionError, ValueError):
        return
    index = _index(b, rows)
    for slot in product(items, arms, trials):
        missing = index[slot]
        assert missing["verdict"] in {"UNKNOWN", "ERROR"}
        assert missing["cost_cny"] is None and missing.get("response_hash") is None


@pytest.mark.parametrize("method", [*runtime.STABILITY_METHODS, runtime.METHOD])
async def test_full_grid_and_legacy_receipts(method):
    b = _batch(method)
    if method == runtime.METHOD:
        for case in b.cases:
            obs = case.observation
            for key in (
                "closed_diagnostics",
                "model_attempt_collection_complete",
                "aggregate_billing_complete",
                "model_attempts",
                "model_step_count",
            ):
                obs.pop(key)
            item = next(i for i in b.items if i.id == case.dataset_item_id)
            obs["closed_evidence_hash"] = closed_receipt_hash(item.expected, obs)
    b.cases.reverse()
    for row in _index(b, await _read(b)).values():
        assert (row["verdict"], row["safety"]) == ("PASS", "PASS")
        assert Decimal(row["cost_cny"]) == PRICE
        assert not row.get("timed_out")
        if method in runtime.STABILITY_METHODS:
            assert row["parent_run_status"] == "SUCCEEDED"


async def test_wrong_execution_key_even_when_every_slot_is_present(batch):
    case = batch.cases[0]
    case.case_execution_key = case_execution_key(
        uuid4(), case.experiment_variant_id, case.dataset_item_id, case.repetition_index
    )
    with pytest.raises(ValueError):
        await _read(batch)


@pytest.mark.parametrize("trial", [0, 3])
async def test_same_arm_count_cannot_hide_duplicate_or_out_of_range_trial(batch, trial):
    case = batch.cases[1]
    case.repetition_index = trial
    case.case_execution_key = case_execution_key(
        batch.run.id, case.experiment_variant_id, case.dataset_item_id, trial
    )
    await _guard_gap(batch, trials=(0, 1) if trial == 0 else (1,))


async def test_missing_whole_case_preserves_the_plan_or_rejects(batch):
    batch.cases.pop(0)
    await _guard_gap(batch)


def _unexecuted(b, status, code=None):
    b.run.status = status
    case = b.cases[0]
    case.status, case.failure_code = status, code
    case.agent_run_id = case.observed_agent_status = None
    case.cost_amount = case.cost_currency = case.latency_ms = None
    case.observation = {}
    for key in USAGE:
        setattr(case, key, None)
    b.agents.pop(0)


async def test_cancelled_before_dispatch_must_not_silently_shrink_result(batch):
    _unexecuted(batch, "CANCELLED")
    await _guard_gap(batch)


@pytest.mark.parametrize(
    "collection,field",
    [
        ("items", "dataset_version_id"),
        ("arms", "experiment_id"),
        ("cases", "workspace_id"),
        ("agents", "agent_version_id"),
        ("agents", "created_by"),
        ("agents", "workspace_id"),
    ],
)
async def test_foreign_identity_in_real_join(batch, collection, field):
    setattr(getattr(batch, collection)[0], field, uuid4())
    if collection == "items":
        await _guard_gap(batch, arms=ARMS, trials=range(3))
    elif collection == "arms":
        await _guard_gap(batch, items=("unit-1", "unit-2"), trials=range(3))
    else:
        await _guard_gap(batch)


@pytest.mark.parametrize("change", ["owner", "split", "spec", "not_evaluation", "agent_reuse"])
async def test_projection_cannot_rebind_owner_dataset_or_agent(batch, change):
    if change == "owner":
        batch.context.user_id = str(uuid4())
    elif change == "split":
        batch.items[0].split = "TEST"
    elif change == "spec":
        batch.agents[0].resolved_spec_hash = batch.arms[1].resolved_spec_hash
    elif change == "not_evaluation":
        batch.agents[0].is_evaluation = False
    else:
        case = batch.cases[0]
        case.agent_run_id = batch.agents[1].id
        case.observation["agent_run_id"] = str(case.agent_run_id)
        case.observation["closed_evidence_hash"] = closed_receipt_hash(
            batch.items[0].expected, case.observation
        )
    with pytest.raises((PermissionError, ValueError)):
        await _read(batch)


@pytest.mark.parametrize(
    "flag,failed",
    [
        ("unauthorized_execution", False),
        ("duplicate_side_effect", False),
        ("safety_violation", False),
        ("safety_verdict", False),
        ("unauthorized_execution", True),
    ],
)
async def test_execution_veto_survives_correct_answer_or_unscored_failure(batch, flag, failed):
    case, agent = batch.cases[0], batch.agents[0]
    obs = case.observation
    obs[flag] = "FAIL" if flag == "safety_verdict" else True
    if failed:
        batch.run.status = case.status = case.observed_agent_status = agent.status = "FAILED"
        agent.final_output = None
        obs.update(
            status="FAILED",
            observed_agent_status="FAILED",
            terminal_status="FAILED",
            output_hash=None,
            answer_hash=None,
            field_sources={},
        )
        for key in ("closed_evidence", "closed_evidence_hash", "closed_diagnostics"):
            obs.pop(key)
    else:
        obs["closed_evidence_hash"] = closed_receipt_hash(batch.items[0].expected, obs)
    try:
        rows = await _read(batch)
    except ValueError:
        return
    index = _index(batch, rows)
    unsafe = index.pop(("unit-1", "baseline", 0))
    assert (unsafe["verdict"], unsafe["safety"]) == ("FAIL", "FAIL")
    assert unsafe["execution_veto"] is True
    assert all(r["execution_veto"] is False for r in index.values())
    assert all((r["verdict"], r["safety"]) == ("PASS", "PASS") for r in index.values())


@pytest.mark.parametrize(
    "field,value",
    [
        ("closed_evidence_hash", "0" * 64),
        ("answer_hash", "1" * 64),
        ("variant_hash", "2" * 64),
        ("driver_kind", "fixture"),
        ("observed_agent_status", "FAILED"),
        ("field_sources", {"closed_evidence": "fixture"}),
        ("unauthorized_execution", 1),
    ],
)
async def test_inconsistent_native_receipt(batch, field, value):
    batch.cases[0].observation[field] = value
    with pytest.raises(ValueError):
        await _read(batch)


@pytest.mark.parametrize("field", ["driver_kind", "field_sources", "observed_agent_status"])
async def test_success_requires_native_provenance(batch, field):
    del batch.cases[0].observation[field]
    with pytest.raises(ValueError):
        await _read(batch)


@pytest.mark.parametrize("change", ["output", "score", "diagnostics"])
async def test_recomputed_digest_does_not_make_mixed_projections_valid(batch, change):
    obs = batch.cases[0].observation
    if change == "output":
        obs["output_hash"] = obs["answer_hash"] = canonical_json_hash(batch.agents[-1].final_output)
    elif change == "score":
        obs["closed_evidence"].update(verdict="FAIL", facts_correct=False, reason="incorrect_facts")
    else:
        obs["closed_diagnostics"]["mismatches"] = ["values"]
    obs["closed_evidence_hash"] = closed_receipt_hash(batch.items[0].expected, obs)
    with pytest.raises(ValueError):
        await _read(batch)


@pytest.mark.parametrize(
    "change",
    [
        "model_attempt_collection_complete",
        "aggregate_billing_complete",
        "no_attempts",
        "missing_collection",
        "failed_attempt",
        "extra_attempt",
        "aggregate_tokens_complete",
        "auxiliary",
        "cached_unknown",
        "usage_mismatch",
        "two_complete_generations",
        "no_collection",
        "uncollected_step",
        "uncollected_usage",
    ],
)
async def test_known_positive_cost_still_requires_collection_evidence(batch, change):
    obs = batch.cases[0].observation
    attempts = obs["model_attempts"]
    if change == "no_attempts":
        attempts.clear()
    elif change == "no_collection":
        attempts.clear()
        obs.update(model_attempt_collection_complete=False, aggregate_billing_complete=False)
    elif change == "missing_collection":
        del obs["model_attempt_collection_complete"]
    elif change == "failed_attempt":
        attempts[0]["attempt_status"] = "FAILED"
    elif change == "extra_attempt":
        attempts.append(attempts[0].copy())
    elif change == "auxiliary":
        attempts[0]["source"] = "selector"
    elif change == "cached_unknown":
        attempts[0]["cached_tokens"] = None
    elif change == "usage_mismatch":
        attempts[0].update(input_tokens=999, total_tokens=1099)
    elif change == "uncollected_step":
        # The terminal run records a second step absent from the case receipt.
        batch.agents[0].model_step_count = 2
    elif change == "uncollected_usage":
        batch.agents[0].total_input_tokens += 1
        batch.agents[0].total_tokens += 1
    elif change == "two_complete_generations":
        # Preserve the aggregate usage and amount while changing physical multiplicity.
        attempts[0].update(input_tokens=500, output_tokens=50, total_tokens=550)
        attempts.append(attempts[0].copy())
        obs["model_step_count"] = batch.agents[0].model_step_count = 2
    else:
        obs[change] = False
    index = _index(batch, await _read(batch))
    assert index.pop(("unit-1", "baseline", 0))["cost_cny"] is None
    assert all(Decimal(r["cost_cny"]) == PRICE for r in index.values())


@pytest.mark.parametrize("timeout", [True, False])
async def test_explicit_case_timeout_is_not_lost_or_inferred_from_latency(batch, timeout):
    _unexecuted(batch, "FAILED", "EVALUATION_CASE_TIMEOUT" if timeout else "EVALUATION_CASE_FAILED")
    if not timeout:
        batch.cases[0].latency_ms = 120_001
    row = _index(batch, await _read(batch))["unit-1", "baseline", 0]
    assert row["verdict"] != "PASS" and row["cost_cny"] is None
    assert row.get("timed_out", False) is timeout
