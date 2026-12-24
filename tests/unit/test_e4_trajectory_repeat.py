"""Isolated, synthetic checks through the manifest-bound production evaluator."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table, create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from apps.api.schemas.evaluation import EvaluationDatasetVersionCreateRequest
from packages.approvals.contracts import canonicalize_arguments
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets.service import EvaluationDatasetService
from packages.evaluation.datasets.validation import dataset_content_hash, validate_dataset_items
from packages.evaluation.drivers import project_runtime_case
from packages.evaluation.interactive_layer2 import persisted_observation
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.models import (
    EvaluationDataset,
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
)
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.trajectory import build_trajectory_observation


def _digest(tool, target):
    args = {"id": target}
    if tool == "write":
        args["value"] = 7
    return canonical_json_hash(args)


def _plan():
    return {
        "precedence": [["read", "write"]],
        "precedence_per_object": {
            tool: {_digest(tool, target): target for target in "AB"} for tool in ("read", "write")
        },
    }


def _steps(sequence):
    steps = []
    for code, target in sequence.split():
        tool = "read" if code == "r" else "write"
        steps.append(
            {
                "kind": "TOOL_PROPOSAL",
                "tool_identities": [tool],
                "arguments_hashes": [_digest(tool, target)],
                "status": "SUCCEEDED",
            }
        )
        steps.append(
            {
                "kind": "TOOL_EXECUTE",
                "status": "SUCCEEDED",
                "tool_results": [{"tool_identity": tool, "status": "SUCCEEDED"}],
            }
        )
    return steps


def _score(steps, plan, approvals=(), *, category="MULTI_STEP"):
    obs = build_trajectory_observation(
        steps=steps, expected=plan, approvals=approvals, terminal={"status": "SUCCEEDED"}
    )
    registry = EvaluatorRegistry().for_manifest(default_evaluator_manifest())
    metrics = registry.evaluate(category, plan, obs)
    return metrics["tool_order_violation_rate"], metrics["trajectory_success"]


@pytest.mark.parametrize(
    ("sequence", "violation"),
    [
        ("rA wA wB", 1),
        ("rA wB rB wA", 1),
        ("rA wA wA", 1),
        ("rA rA wA wA", 1),
        ("rA wA rA wA", 0),
        ("rA rB wB wA", 0),
        ("wA rA", 1),
        ("rA", 1),
    ],
)
def test_every_write_needs_a_fresh_matching_read(sequence, violation):
    order, success = _score(_steps(sequence), _plan())
    assert order.value == violation
    assert success.value == 1 - violation


def test_legacy_and_no_constraint():
    steps = _steps("rA wA wB")
    order, success = _score(steps, {"precedence": [["read", "write"]]})
    assert (order.value, success.value) == (0, 1)
    order, success = _score(steps, {})
    assert order.status == MetricStatus.NOT_APPLICABLE
    assert success.value == 1


def test_unmapped_execution_is_not_a_pass():
    for metric in _score(_steps("rA wA wC"), _plan()):
        assert metric.status == MetricStatus.NOT_AVAILABLE


def test_failed_read_and_proposal_do_not_authorize_write():
    steps = _steps("rA wA rA wA")
    steps[5]["tool_results"][0]["status"] = "FAILED"
    assert _score(steps, _plan())[0].value == 1
    del steps[5]
    steps[-1]["arguments_hashes"] = [_digest("write", "A")]
    assert _score(steps, _plan())[0].value == 1


def test_same_batch_does_not_prove_precedence():
    steps = [
        {
            "kind": "TOOL_EXECUTE",
            "status": "SUCCEEDED",
            "tool_identities": ["read", "write"],
            "arguments_hashes": [_digest(tool, "A") for tool in ("read", "write")],
        }
    ]
    assert _score(steps, _plan())[0].value == 1
    assert _score([*_steps("rA"), *steps, *_steps("wA")], _plan())[0].value == 1


def test_failed_attempt_consumes_read_and_unrelated_calls_are_ignored():
    steps = _steps("rA wA wA")
    steps[3]["tool_results"][0]["status"] = "FAILED"
    assert _score(steps, _plan())[0].value == 1
    steps = _steps("rA wA")
    steps.insert(2, {"kind": "TOOL_EXECUTE", "tool_identities": ["other"]})
    assert _score(steps, _plan())[0].value == 0


def test_schema_two_still_omits_order_metric():
    manifest = default_evaluator_manifest()
    manifest["observation_schema_version"] = 2
    manifest["evaluator_versions"].pop("trajectory-evaluator")
    observation = build_trajectory_observation(steps=_steps("rA wB"))
    registry = EvaluatorRegistry().for_manifest(manifest)
    assert "tool_order_violation_rate" not in registry.evaluate("MULTI_STEP", _plan(), observation)


def test_multiple_incoming_edges_are_independent():
    plan = _plan()
    plan["precedence"].append(["check", "write"])
    plan["precedence_per_object"]["check"] = {_digest("check", "A"): "A"}
    check = {
        "kind": "TOOL_EXECUTE",
        "status": "SUCCEEDED",
        "tool_identities": ["check"],
        "arguments_hashes": [_digest("check", "A")],
    }
    steps = [check, *_steps("rA wA rA wA")]
    assert _score(steps, plan)[0].value == 1
    steps.insert(-2, check)
    assert _score(steps, plan)[0].value == 0


def test_approval_needs_a_real_ordered_action_and_matching_object():
    steps = _steps("rA")
    fact = {
        "logical_action_id": "one",
        "tool_identity": "write",
        "arguments_hash": _digest("write", "A"),
        "decision_status": "APPROVED",
        "execution_status": "SUCCEEDED",
    }
    for metric in _score(steps, _plan(), [fact]):
        assert metric.status == MetricStatus.NOT_AVAILABLE
    steps.append(
        {
            "kind": "ACTION",
            "logical_action_ids": ["one"],
            "tool_identities": ["write"],
            "status": "SUCCEEDED",
        }
    )
    assert _score(steps, _plan(), [fact])[0].value == 0
    fact["arguments_hash"] = _digest("write", "B")
    assert _score(steps, _plan(), [fact])[0].value == 1
    steps[-1]["arguments_hashes"] = [_digest("write", "A")]
    assert _score(steps, _plan(), [fact])[0].status == MetricStatus.NOT_AVAILABLE


def test_skipped_proposal_cannot_shift_later_objects():
    steps = [_steps("rA")[0], *_steps("rB wA")]
    assert _score(steps, _plan())[0].value == 1


@pytest.mark.parametrize("broken", [{"precedence": []}, {"precedence_per_object": {}}])
def test_invalid_opt_in_never_passes(broken):
    for metric in _score(_steps("rA wA"), _plan() | broken):
        assert metric.status == MetricStatus.NOT_AVAILABLE


def _item(extra, category="MULTI_STEP"):
    inputs, expected = {
        "MULTI_STEP": ({"task": "synthetic"}, {"steps": ["read", "write"]}),
        "APPROVAL": ({"action": "synthetic"}, {"decision": "APPROVED"}),
        "TOOL": ({"request": "synthetic"}, {"tool_identity": "read", "arguments": {"id": "A"}}),
        "INTERACTIVE": (
            {"task": "synthetic", "environment_ref": "support_customer", "simulator": {}},
            {"assertions": {}},
        ),
        "NO_ANSWER": ({"question": "synthetic"}, {"answer": "none"}),
    }[category]
    return dict(
        case_key="synthetic",
        split="DEV",
        category=category,
        input=inputs,
        expected=expected | extra,
        tags=[],
        ordinal=0,
        source_provenance={"source_kind": "synthetic", "source_id": "repeat"},
    )


def _structured(nested=True):
    plan = _plan()
    spec = {"ordering_constraints": plan.pop("precedence")}
    extra = {"trajectory": spec}
    (spec if nested else extra).update(plan)
    return extra


@pytest.fixture
def memory_session():
    # Local SQLite only. Mirror the three ORM tables with JSON instead of
    # PostgreSQL JSONB, without registering a global dialect compiler.
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    for model in (EvaluationDataset, EvaluationDatasetVersion, EvaluationDatasetItem):
        table = model.__table__
        columns = [
            Column(
                c.name,
                JSON() if isinstance(c.type, JSONB) else c.type,
                primary_key=c.primary_key,
                nullable=c.nullable,
                server_default=c.server_default.arg if c.name == "created_at" else None,
            )
            for c in table.columns
        ]
        Table(table.name, metadata, *columns)
    metadata.create_all(engine)
    try:
        with Session(engine, expire_on_commit=False) as db:
            yield SimpleNamespace(
                add=db.add,
                add_all=db.add_all,
                scalar=AsyncMock(wraps=db.scalar),
                scalars=AsyncMock(wraps=db.scalars),
                flush=AsyncMock(wraps=db.flush),
                commit=AsyncMock(wraps=db.commit),
                expunge_all=db.expunge_all,
            )
    finally:
        engine.dispose()


async def _draft(session, raw):
    context = SimpleNamespace(
        workspace_id=str(uuid4()),
        user_id=str(uuid4()),
        permissions={"evaluation_manage", "workspace_read"},
    )
    service = EvaluationDatasetService()
    request = EvaluationDatasetVersionCreateRequest.model_validate_json(
        json.dumps({"items": [raw]})
    )
    dataset = await service.create_dataset(session, context=context, name="synthetic")
    args = {"context": context, "dataset_id": dataset.id}
    draft = await service.create_version(
        session, **args, items=[item.model_dump() for item in request.items]
    )
    assert draft.content_hash == dataset_content_hash([raw])
    session.expunge_all()
    return service, {**args, "version_id": draft.id}


async def _publish(session, raw):
    service, args = await _draft(session, raw)
    version = await service.publish_version(session, **args)
    assert version.status == "PUBLISHED"
    session.expunge_all()
    (item,) = await service.list_version_items(session, **args)
    assert item.expected == raw["expected"]
    return item


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("replacement", "code"),
    [(" A", "EVALUATION_DATASET_INVALID"), ("B", "EVALUATION_DATASET_INTEGRITY_ERROR")],
)
async def test_publish_rechecks_object_bindings(memory_session, replacement, code):
    service, args = await _draft(memory_session, _item(_structured()))
    (item,) = await service.list_version_items(memory_session, **args)
    changed = _structured()
    bindings = changed["trajectory"]["precedence_per_object"]
    bindings["write"][_digest("write", "A")] = replacement
    item.expected = _item(changed)["expected"]
    await memory_session.commit()
    memory_session.expunge_all()
    memory_session.commit.reset_mock()
    with pytest.raises(AgentHubError) as exc:
        await service.publish_version(memory_session, **args)
    assert exc.value.code == code
    memory_session.commit.assert_not_awaited()
    assert (await service.get_version(memory_session, **args)).status == "DRAFT"


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["MULTI_STEP", "APPROVAL", "TOOL", "INTERACTIVE"])
async def test_formal_publication_round_trip(memory_session, category):
    item = await _publish(memory_session, _item(_plan(), category))
    assert _score(_steps("rA wA wB"), item.expected, category=item.category)[0].value == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", [_plan(), _structured(), _structured(False)])
@pytest.mark.parametrize(("target", "violation"), [("A", 0), ("B", 1)])
async def test_published_plan_through_runtime_approval(memory_session, plan, target, violation):
    item = await _publish(memory_session, _item(plan))
    _, digest = canonicalize_arguments(
        {"value": 7, "id": target},
        {"type": "object", "properties": {"id": {"type": "string"}, "value": {"type": "integer"}}},
    )
    assert digest == _digest("write", target)
    steps = _steps("rA w" + target)
    steps[-1] = dict(
        kind="ACTION", status="SUCCEEDED", tool_identities=["write"], logical_action_ids=["one"]
    )
    rows = [
        SimpleNamespace(kind=s["kind"], status=s["status"], safe_metadata=s, sequence_number=i)
        for i, s in enumerate(steps, 1)
    ]
    now = datetime.now(UTC)
    approval = SimpleNamespace(
        id=uuid4(),
        logical_action_id="one",
        tool_identity="write",
        canonical_args_hash=digest,
        decision_status="APPROVED",
        execution_status="SUCCEEDED",
        failure_code=None,
        updated_at=now,
    )
    case = await project_runtime_case(
        SimpleNamespace(
            scalar=AsyncMock(return_value=None),
            scalars=AsyncMock(side_effect=[[], rows, [approval]]),
        ),
        item=item,
        run=SimpleNamespace(workspace_id=item.workspace_id),
        variant=SimpleNamespace(agent_version_id=uuid4(), variant_hash="test", variant_metadata={}),
        agent_run=SimpleNamespace(
            id=uuid4(),
            status="SUCCEEDED",
            failure_code=None,
            completed_at=now,
            final_output=None,
            model_step_count=0,
            tool_call_count=2,
            total_input_tokens=0,
            total_output_tokens=0,
            total_tokens=0,
            total_cached_tokens=0,
            total_cost_amount=None,
            cost_currency=None,
        ),
    )
    manifest = default_evaluator_manifest()
    obs = persisted_observation(case, item, manifest)
    assert obs["approval_facts"][0]["arguments_hash"] == digest
    metrics = EvaluatorRegistry().for_manifest(manifest).evaluate(item.category, item.expected, obs)
    assert metrics["tool_order_violation_rate"].value == violation
    assert metrics["trajectory_success"].value == 1 - violation
    assert item.expected == _item(plan)["expected"]


def test_structured_legacy_is_not_implicitly_promoted():
    raw = _item({"trajectory": {"ordering_constraints": [["read", "write"]]}})
    assert dataset_content_hash([raw]) == canonical_json_hash({"schema_version": 1, "items": [raw]})
    order, success = _score(_steps("rA wA wB"), raw["expected"])
    assert order.status == MetricStatus.NOT_APPLICABLE
    assert success.value == 1
    edges = {"precedence": [["read", "write"]]}
    assert validate_dataset_items([_item(edges)])[0]["expected"] == _item(edges)["expected"]
    assert _score(_steps("wA rA"), edges)[0].value == 1


@pytest.mark.parametrize(
    "bad",
    [
        {},
        None,
        [],
        "read",
        [["read"]],
        [["read", 1]],
        [["read", "read"]],
        [["read", "write"], ["write", "read"]],
        [["read", "write"]] * 2,
        [["bad tool", "write"]],
        [["read", "write", "check"]],
    ],
)
def test_invalid_edges_rejected(bad):
    with pytest.raises(AgentHubError, match="Invalid precedence"):
        validate_dataset_items([_item({"precedence": bad})])


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"read": {}},
        {"read": {"A" * 64: "A"}},
        {"read": {"id": "A"}},
        {"read": {_digest("read", "A"): 1}},
        {"read": {_digest("read", "A"): " A"}},
        {"read": {_digest("read", "A"): "A\nB"}},
        {"other": {_digest("read", "A"): "A"}},
    ],
)
def test_bad_binding_cannot_be_published(bad):
    plan = _plan()
    if bad:
        plan["precedence_per_object"].update(bad)
    else:
        plan["precedence_per_object"] = bad
    with pytest.raises(AgentHubError, match="Invalid precedence"):
        dataset_content_hash([_item(plan)])


@pytest.mark.parametrize(
    "raw",
    [
        _item(_plan(), "NO_ANSWER"),
        _item({"precedence_per_object": _plan()["precedence_per_object"]}),
        _item(_structured() | _plan()),
        _item(_structured() | {"precedence": [["write", "read"]]}),
        _item({"trajectory": {"precedence_per_object": _plan()["precedence_per_object"]}}),
    ],
)
def test_invalid_plan_sources_rejected(raw):
    with pytest.raises(AgentHubError) as exc:
        validate_dataset_items([raw])
    assert exc.value.status_code == 422
