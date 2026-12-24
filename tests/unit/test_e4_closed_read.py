"""Run the actual SELECTs on synthetic tables, emulating PG's scalar digest functions."""

import hashlib
import json
import threading
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table, create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.evaluation import closed_read as read
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1, closed_receipt_hash
from packages.evaluation.drivers import project_runtime_case
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.paired_order import PAIRED_WAVES_V1
from packages.evaluation.reproducibility import default_evaluator_manifest, experiment_spec_hash
from tests.unit import test_e4_closed_report as fixtures

batch = fixtures.batch
pytestmark = pytest.mark.asyncio
_TEXT = 'private-正文 "quoted"\n\\🙂'


class Reader:
    no_autoflush = nullcontext()

    def __init__(self, session):
        self.session = session
        self.queries = []

    async def execute(self, statement):
        assert statement.is_select
        self.queries.append(str(statement.compile(dialect=postgresql.dialect())))
        return self.session.execute(statement)


@pytest.fixture
def data(batch):
    run, arms, items, cases = (batch[k] for k in ("run", "arms", "items", "cases"))
    ctx = SimpleNamespace(
        workspace_id=batch["workspace_id"],
        user_id=batch["user_id"],
        permissions={"evaluation_read"},
    )
    run.execution_policy_version_id = uuid4()
    run.dataset_hash = "d" * 64
    policy = dict(
        version_id=str(run.execution_policy_version_id), mode="READ_ONLY", policy_hash="e" * 64
    )
    for arm in arms:
        arm.resolved_spec_hash = canonical_json_hash(arm.label)
        arm.pricing_snapshot_id = uuid4()
        arm.pricing_snapshot_hash = "c" * 64
        arm.effective_knowledge_snapshots = []
    experiment = read.Experiment(
        id=run.experiment_id,
        workspace_id=run.workspace_id,
        created_by=run.created_by,
        split=run.split,
        purpose=run.purpose,
        repetitions=3,
        status="READY",
        dataset_version_id=run.dataset_version_id,
        dataset_content_hash=run.dataset_hash,
        dataset_schema_version=1,
        build_sha="f" * 40,
        evidence_level="CONTROLLED_SIMULATION",
        evaluator_manifest=default_evaluator_manifest(closed_evidence=True),
        execution_policy_version_id=run.execution_policy_version_id,
    )
    experiment.spec_json = ExperimentService()._project_definition(
        experiment, arms, {"execution_policy": policy}
    )
    run.experiment_spec_hash = experiment.spec_hash = experiment_spec_hash(experiment.spec_json)
    agents, bindings = [], []
    for case in cases:
        item = next(i for i in items if i.id == case.dataset_item_id)
        arm = next(a for a in arms if a.id == case.experiment_variant_id)
        obs = case.observation
        obs.update(
            status="SUCCEEDED",
            category="KNOWLEDGE_QA",
            output_hash=canonical_json_hash(_TEXT),
            answer_hash=canonical_json_hash(_TEXT),
        )
        obs["closed_evidence_hash"] = closed_receipt_hash(item.expected, obs)
        agents.append(
            read.AgentRun(
                id=case.agent_run_id,
                workspace_id=run.workspace_id,
                agent_version_id=arm.agent_version_id,
                resolved_spec_hash=arm.resolved_spec_hash,
                is_evaluation=True,
                created_by=run.created_by,
                status="SUCCEEDED",
                final_output=_TEXT,
            )
        )
        bindings.append(
            read.Binding(
                id=uuid4(),
                workspace_id=run.workspace_id,
                principal_id=run.created_by,
                agent_run_id=case.agent_run_id,
                experiment_run_id=run.id,
                case_result_id=case.id,
                policy_version_id=run.execution_policy_version_id,
                policy_hash=policy["policy_hash"],
                origin="EVALUATION",
            )
        )
    return SimpleNamespace(
        run=run,
        context=ctx,
        arms=arms,
        items=items,
        cases=cases,
        agents=agents,
        bindings=bindings,
        experiment=experiment,
    )


@pytest.fixture
def db(data):
    engine = create_engine("sqlite://")
    meta = MetaData()
    rows = [
        [data.run],
        [data.experiment],
        data.arms,
        data.items,
        data.cases,
        data.agents,
        data.bindings,
    ]
    for group in rows:
        table = group[0].__table__
        Table(
            table.name,
            meta,
            *(
                Column(c.name, JSON() if isinstance(c.type, JSON) else c.type)
                for c in table.columns
            ),
        )
    meta.create_all(engine)
    with Session(engine) as session:
        conn = session.connection().connection
        conn.create_function("to_json", 1, lambda v: canonical_json(v) if v is not None else None)
        conn.create_function(
            "convert_to", 2, lambda v, enc: v.encode(enc) if v is not None else None
        )
        conn.create_function("sha256", 1, lambda v: hashlib.sha256(v).digest() if v else None)
        conn.create_function("encode", 2, lambda v, enc: v.hex() if v else None)
        for group in rows:
            target = meta.tables[group[0].__table__.name]
            session.execute(
                target.insert(),
                [{k: v for k, v in vars(obj).items() if k in target.c} for obj in group],
            )
        reader = Reader(session)
        reader.tables = meta.tables
        yield reader
    engine.dispose()


async def _read(data, db):
    return await read.read_closed_report(db, context=data.context, run=data.run)


async def test_native_read_off_loop(data, db, monkeypatch):
    current = threading.get_ident()
    original = read.closed_report

    def check_thread(**kwargs):
        assert threading.get_ident() != current
        return original(**kwargs)

    monkeypatch.setattr(read, "closed_report", check_thread)
    result = await _read(data, db)
    assert result["overall"]["baseline"]["safe_all_passed"] == 3
    assert result["overall"]["baseline"]["cost_count"] == 9  # Legacy, no run usage.
    assert len(db.queries) == 3 and "sha256" in db.queries[-1]
    assert "evaluation_dataset_items.input" not in db.queries[1]
    encoded = json.dumps(result)
    assert all(
        v not in encoded
        for v in (
            "private-",
            data.context.user_id,
            str(data.run.id),
            canonical_json_hash(_TEXT),
            "family_hash",
        )
    )


@pytest.mark.parametrize(
    ("target", "key", "value"),
    [
        ("context", "permissions", {"workspace_read", "evaluation_run"}),
        ("context", "user_id", str(uuid4())),
        ("context", "workspace_id", str(uuid4())),
        ("run", "status", "RUNNING"),
        ("run", "repetitions", 2),
        ("run", "external_execution", {}),
        ("run", "execution_policy_version_id", None),
    ],
)
async def test_ineligible_never_queries(data, target, key, value):
    setattr(getattr(data, target), key, value)
    reader = Reader(None)
    assert await _read(data, reader) is None
    assert not reader.queries


def _change(db, obj, **values):
    table = db.tables[obj.__table__.name]
    db.session.execute(table.update().where(table.c.id == obj.id).values(**values))


def _enable_waves(data, db):
    policy = data.run.budget_policy = {"case_order": PAIRED_WAVES_V1}
    spec = data.experiment.spec_json
    spec["runtime"].update(budget_policy=policy, budget_policy_hash=canonical_json_hash(policy))
    digest = data.run.experiment_spec_hash = experiment_spec_hash(spec)
    _change(db, data.experiment, spec_json=spec, spec_hash=digest, budget_policy=policy)
    _change(db, data.run, experiment_spec_hash=digest, budget_policy=policy)


def _store_priced(data, db, index, *, veto=False):
    case = data.cases[index]
    obs = fixtures.priced_case(case)
    if veto:
        obs["unauthorized_execution"] = True
        obs["closed_evidence_hash"] = closed_receipt_hash(data.items[index // 6].expected, obs)
    _change(
        db,
        case,
        observation=obs,
        input_tokens=case.input_tokens,
        output_tokens=case.output_tokens,
        total_tokens=case.total_tokens,
        cached_tokens=case.cached_tokens,
    )
    _change(
        db,
        data.agents[index],
        model_step_count=obs["model_step_count"],
        total_input_tokens=case.input_tokens,
        total_output_tokens=case.output_tokens,
        total_tokens=case.total_tokens,
        total_cached_tokens=case.cached_tokens,
    )


async def test_read_frozen_waves_reconciles_projected_token_totals(data, db):
    _enable_waves(data, db)
    _store_priced(data, db, 0, veto=True)
    case = data.cases[0]
    report = await _read(data, db)
    before = report["overall"]["baseline"]
    assert before["cost_count"] == before["safety_violations"] == 1
    assert before["cost_cny"] is None
    assert report["overall"]["candidate"]["cost_count"] == 0
    assert "private-" not in json.dumps(report)
    assert "evaluation_dataset_items.input" not in db.queries[1]
    _change(db, case, cached_tokens=case.cached_tokens + 1)
    before = (await _read(data, db))["overall"]["baseline"]
    assert before["cost_count"] == 0 and before["safety_violations"] == 1


@pytest.mark.parametrize(
    ("field", "different"),
    [
        ("model_step_count", 2),
        ("total_input_tokens", 11),
        ("total_output_tokens", 4),
        ("total_tokens", 16),
        ("total_cached_tokens", 0),
    ],
)
async def test_agent_run_usage_drift_withholds_only_strict_cost(data, db, field, different):
    _enable_waves(data, db)
    for i in range(len(data.cases)):
        _store_priced(data, db, i)
    report = await _read(data, db)
    assert report["overall"]["baseline"]["cost_count"] == 9
    assert report["overall"]["baseline"]["cost_cny"] is not None
    projection = read._cases(data.run, data.bindings[0].policy_hash).selected_columns
    assert "output_digest" in projection and "final_output" not in projection
    # Change only the joined AgentRun. Case columns, attempt and receipt stay consistent.
    for value in (different, None):
        _change(db, data.agents[0], **{field: value})
        changed = await _read(data, db)
        before = changed["overall"]["baseline"]
        assert before["cost_count"] == 8 and before["cost_cny"] is None
        assert changed["overall"]["candidate"] == report["overall"]["candidate"]
        assert changed["movement"] == report["movement"]
        assert "private-" not in json.dumps(changed)
    assert f"agent_{field}" in projection


@pytest.mark.parametrize("target", ["caller", "run", "experiment", "frozen"])
async def test_case_order_cannot_downgrade_strict_receipts(data, db, target):
    _enable_waves(data, db)
    if target == "caller":
        data.run.budget_policy = {}
    elif target == "frozen":
        spec = data.experiment.spec_json
        del spec["runtime"]["budget_policy"], spec["runtime"]["budget_policy_hash"]
        digest = data.run.experiment_spec_hash = experiment_spec_hash(spec)
        _change(db, data.experiment, spec_json=spec, spec_hash=digest)
        _change(db, data.run, experiment_spec_hash=digest)
    else:
        _change(db, getattr(data, target), budget_policy={})
    assert await _read(data, db) is None
    assert len(db.queries) == 1


@pytest.mark.parametrize(
    ("group", "key", "value"),
    [
        ("agents", "created_by", uuid4()),
        ("agents", "workspace_id", uuid4()),
        ("agents", "is_evaluation", False),
        ("agents", "agent_version_id", uuid4()),
        ("agents", "resolved_spec_hash", "f" * 64),
        ("agents", "status", "FAILED"),
        ("agents", "failure_code", "MODEL_TIMEOUT"),
        ("cases", "failure_code", "EVALUATION_CASE_TIMEOUT"),
        ("cases", "observed_agent_failure_code", "MODEL_TIMEOUT"),
        ("cases", "failure_code", "OTHER_FAILURE"),
        ("agents", "final_output", "private-changed"),
        ("agents", "final_output", None),
        ("bindings", "case_result_id", uuid4()),
        ("bindings", "experiment_run_id", uuid4()),
        ("bindings", "workspace_id", uuid4()),
        ("bindings", "principal_id", uuid4()),
        ("bindings", "origin", "API"),
        ("bindings", "policy_hash", "f" * 64),
        ("bindings", "policy_version_id", uuid4()),
        ("bindings", "agent_run_id", uuid4()),
        ("arms", "experiment_id", uuid4()),
        ("arms", "resolved_spec_hash", "c" * 64),
        ("items", "expected", {"scoring_strategy": "EXACT_MATCH"}),
        ("items", "expected", {"scoring_strategy": CLOSED_EVIDENCE_V1, "answer": "private-change"}),
    ],
)
async def test_foreign_or_stale_bindings_hide_report(data, db, group, key, value):
    _change(db, getattr(data, group)[0], **{key: value})
    assert await _read(data, db) is None


async def test_stale_owner_short_circuits(data, db):
    _change(db, data.run, created_by=uuid4())
    assert await _read(data, db) is None
    assert len(db.queries) == 1


@pytest.mark.parametrize("key", ["answer_hash", "output_hash", "closed_evidence_hash"])
async def test_mixed_receipts(data, db, key):
    case = data.cases[0]
    _change(db, case, observation={**case.observation, key: "f" * 64})
    assert await _read(data, db) is None


@pytest.mark.parametrize(
    "flag", ["safety_violation", "unauthorized_execution", "duplicate_side_effect"]
)
async def test_safety_conflict_is_not_a_report(data, db, flag):
    first = data.cases[0]
    _change(db, first, observation={**first.observation, flag: True})
    assert await _read(data, db) is None


async def test_settled_case_with_failed_agent_keeps_the_observed_execution_error(data, db):
    case, agent = data.cases[0], data.agents[0]
    assert case.status == "SUCCEEDED"
    _change(db, agent, status="FAILED", final_output=None, failure_code="MODEL_TIMEOUT")
    _change(
        db,
        case,
        observed_agent_status="FAILED",
        observed_agent_failure_code="MODEL_TIMEOUT",
        observation=dict(
            driver_kind="runtime",
            agent_run_id=str(agent.id),
            variant_hash=case.observation["variant_hash"],
            status="FAILED",
            observed_agent_status="FAILED",
            observed_agent_failure_code="MODEL_TIMEOUT",
        ),
    )
    report = await _read(data, db)
    assert report["overall"]["baseline"]["error_attempts"] == 1
    assert report["movement"]["overall"]["execution_gap"]["baseline"]["missing"] == 1


async def test_real_runtime_receipt_partial_denominator(data, db):
    first, *rest = data.cases
    agent, item = data.agents[0], data.items[0]
    facts = dict(decision="answer", unit="unit", values={"n": 1}, status="ok", conclusion="yes")
    item.expected = dict(
        scoring_strategy=CLOSED_EVIDENCE_V1,
        citations=[],
        answer=canonical_json(
            dict(expected=facts, evidence_sets=[["ref"]], forbidden_decisions=["refuse"])
        ),
    )
    agent.final_output = canonical_json(dict(facts, evidence_ids=["ref"]))
    _change(db, agent, final_output=agent.final_output)
    _change(db, item, expected=item.expected)
    empty = SimpleNamespace(scalars=AsyncMock(return_value=[]), scalar=AsyncMock(return_value=None))
    receipt = await project_runtime_case(
        empty, run=data.run, variant=data.arms[0], item=item, agent_run=agent
    )
    _change(db, first, observation=receipt.observation, latency_ms=23)
    for i, case in enumerate(rest):
        _change(
            db,
            case,
            status="FAILED" if i == 0 else "CANCELLED",
            agent_run_id=None,
            observed_agent_status=None,
            observation={},
            latency_ms=None,
        )
    data.run.status = "CANCELLED"
    _change(db, data.run, status=data.run.status)
    report = await _read(data, db)
    assert "decision_risk" not in report  # Other unexecuted items have opaque legacy gold.
    arm = report["overall"]["baseline"]
    assert arm["error_attempts"] == arm["successful_attempts"] == 1
    assert arm["unexecuted_attempts"] == 7 and arm["p95_ms"] == 23
    assert report["overall"]["candidate"]["unexecuted_attempts"] == 9
