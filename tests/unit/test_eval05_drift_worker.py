"""Isolated ORM lifecycle and synthetic, network-free production worker boundaries."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio

from apps.worker.tasks import judge_calibration as worker
from packages.control_plane.rbac import EVALUATION_MANAGE, EVALUATION_RUN
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration import prediction
from packages.evaluation.calibration.models import RubricVersion
from packages.evaluation.calibration.reviews import CalibrationSet, Labels, ReviewService
from packages.evaluation.scoring.models import EvaluationProfile
from packages.model_gateway.contracts import ModelCapabilities, ModelResponse
from tests.unit.test_eval05_calibration import session as memory_session

session = memory_session


class Factory:
    def __init__(self, db):
        self.db = db

    @asynccontextmanager
    async def begin(self):
        try:
            yield self.db
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise

    __call__ = begin


def test_default_off_and_invalid_authorization(monkeypatch):
    monkeypatch.setattr(
        worker, "run_in_worker_runtime", lambda *_: pytest.fail("unexpected worker")
    )
    monkeypatch.delenv(worker.ENV, raising=False)
    worker.monitor_judge_drift.run()
    monkeypatch.setenv(worker.ENV, '[{"workspace_id":"not-authorized"}]')
    with pytest.raises(AgentHubError):
        worker.monitor_judge_drift.run()


@pytest_asyncio.fixture
async def case(session, monkeypatch):
    workspace, actor = uuid4(), uuid4()
    connection = session.db.connection()
    connection.exec_driver_sql("CREATE TABLE users (id TEXT PRIMARY KEY, is_active INTEGER)")
    connection.exec_driver_sql("INSERT INTO users VALUES (?, 1)", (actor.hex,))
    context = SimpleNamespace(
        workspace_id=str(workspace),
        user_id=str(actor),
        permissions={EVALUATION_MANAGE, EVALUATION_RUN},
    )
    profile = SimpleNamespace(
        id=uuid4(),
        workspace_id=workspace,
        provider_credential_id=uuid4(),
        model="synthetic",
        temperature=Decimal("0"),
        timeout_seconds=Decimal("10"),
        max_tokens=64,
        capabilities=ModelCapabilities(max_context_tokens=16000),
    )
    credential = SimpleNamespace(
        id=profile.provider_credential_id,
        workspace_id=workspace,
        enabled=True,
        provider="synthetic",
        base_url=None,
    )
    monkeypatch.setattr(
        prediction.TenantService,
        "get_workspace_access",
        AsyncMock(return_value=SimpleNamespace(context=context)),
    )
    monkeypatch.setattr(
        prediction.ModelProfileResolver, "resolve_chain", AsyncMock(return_value=(profile,))
    )
    monkeypatch.setattr(
        prediction.SqlAlchemyModelGatewayRepository,
        "get_provider_credential",
        AsyncMock(return_value=credential),
    )
    rubric = RubricVersion(
        workspace_id=workspace,
        created_by=actor,
        name="binary",
        version="1",
        dimensions={"correct": "correct answer"},
    )
    target = EvaluationProfile(workspace_id=workspace, name="example", created_by=actor)
    session.add(rubric)
    session.add(target)
    await session.flush()
    service = ReviewService(session, workspace)
    gold = {"a": "PASS", "b": "REJECT", "dev": "PASS"}
    payload = CalibrationSet(
        profile_id=target.id,
        scorer_id="judge",
        model_profile_id=profile.id,
        model=profile.model,
        prompt_version=prediction.PROMPT_VERSION,
        rubric_version_id=rubric.id,
        language="en",
        samples=[
            dict(
                key=k,
                split="DEV" if k == "dev" else "HOLDOUT",
                prompt="example " + k,
                answer="test",
                prediction=v,
            )
            for k, v in gold.items()
        ],
    )
    run = await service.create(actor, payload)
    for _ in range(2):
        await service.review(run.id, uuid4(), Labels(labels=gold))
    await service.adjudicate(run.id, actor, Labels(labels={}))
    run.next_check_at = datetime.now(UTC) - timedelta(days=1)
    await session.commit()
    binding = worker.DriftBinding(
        workspace_id=workspace,
        actor_id=actor,
        run_id=run.id,
        report_hash=run.report_hash,
        max_samples=2,
    )
    monkeypatch.setenv(worker.ENV, "[" + binding.model_dump_json() + "]")
    assert worker.bindings() == [binding]
    generate = AsyncMock()
    monkeypatch.setattr(worker.SessionScopedModelGenerator, "generate_resolved", generate)
    return SimpleNamespace(
        binding=binding,
        service=service,
        context=context,
        profile=profile,
        credential=credential,
        generate=generate,
        factory=Factory(session),
        run=run,
    )


def response(text, model="synthetic"):
    return ModelResponse(provider="synthetic", model=model, content=text, finish_reason="stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [True, False])
async def test_authorized_worker(case, drift):
    c = case
    c.generate.side_effect = [response("PASS"), response("PASS" if drift else "REJECT")]
    with pytest.raises(AgentHubError):
        await c.service.check_drift(
            c.run.id, c.binding.actor_id, Labels(labels={"a": "PASS", "b": "REJECT"})
        )
    await worker.run_checks(c.factory, [c.binding])
    assert c.generate.await_count == 2
    for call in c.generate.await_args_list:
        ctx, plan, req = call.args
        assert ctx == c.context and plan.primary.id == c.profile.id
        assert not plan.fallbacks and not req.tools and plan.retry_policy.max_attempts == 1
        data = json.loads(req.messages[1].content)
        assert set(data) == {"language", "domain", "rubric", "prompt", "answer", "reference"}
        assert data["prompt"] in ("example a", "example b")
    row = await c.service.get(c.run.id, lock=True)
    assert row.status == ("REJECTED" if drift else "CALIBRATED")
    assert row.report_hash == c.binding.report_hash
    assert row.drift_checks[0]["execution_hash"] == row.judge_config["execution_hash"]
    assert await worker.recheck(c.factory, c.binding) == "SKIPPED"
    assert c.generate.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["permission", "profile", "credential", "report", "missing", "workspace", "prompt"]
)
async def test_refuses_unverified_before_dispatch(case, fault):
    c = case
    binding = c.binding
    if fault == "permission":
        c.context.permissions.remove(EVALUATION_RUN)
    elif fault == "profile":
        c.profile.temperature = Decimal("0.3")
    elif fault == "credential":
        c.credential.enabled = False
    elif fault == "report":
        binding = binding.model_copy(update={"report_hash": "a" * 64})
    elif fault == "workspace":
        binding = binding.model_copy(update={"workspace_id": uuid4()})
    else:
        async with c.factory.begin():
            row = await c.service.get(c.run.id)
            config = dict(row.judge_config)
            if fault == "missing":
                config.pop("execution_hash")
            else:
                config["prompt_version"] = "unknown"
            row.judge_config = config
            row.report_hash = worker.report_hash(row)
            binding = binding.model_copy(update={"report_hash": row.report_hash})
    with pytest.raises(AgentHubError):
        await worker.recheck(c.factory, binding)
    c.generate.assert_not_awaited()
    assert not (await c.service.get(c.run.id)).drift_checks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [TimeoutError("private"), response("PASS", "other"), response("PASS or REJECT")]
)
async def test_ambiguous_batch_never_replays(case, failure):
    c = case
    c.generate.side_effect = [response("PASS"), failure]
    with pytest.raises(RuntimeError, match="require attention"):
        await worker.run_checks(c.factory, [c.binding])
    assert await worker.recheck(c.factory, c.binding) == "NEEDS_ATTENTION"
    assert c.generate.await_count == 2
    row = await c.service.get(c.run.id)
    assert row.next_check_at == c.run.next_check_at
    assert row.drift_checks[-1]["status"] == "UNKNOWN_OUTCOME"
    assert "private" not in str(row.drift_checks)


@pytest.mark.asyncio
async def test_crash_after_reservation_fences_redelivery(case):
    import asyncio

    c = case
    c.generate.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await worker.recheck(c.factory, c.binding)
    row = await c.service.get(c.run.id)
    assert row.drift_checks[-1]["status"] == "DISPATCH_RESERVED"
    assert row.next_check_at == c.run.next_check_at
    assert await worker.recheck(c.factory, c.binding) == "NEEDS_ATTENTION"
    c.generate.assert_awaited_once()


@pytest.mark.asyncio
async def test_revoked_between_samples_stops_dispatch(case):
    c = case

    async def revoke(*args):
        c.context.permissions.clear()
        return response("PASS")

    c.generate.side_effect = revoke
    assert await worker.recheck(c.factory, c.binding) == "NEEDS_ATTENTION"
    c.generate.assert_awaited_once()
    row = await c.service.get(c.run.id)
    assert row.next_check_at == c.run.next_check_at
    assert row.drift_checks[-1]["status"] == "UNKNOWN_OUTCOME"


@pytest.mark.asyncio
async def test_task_loads_only_server_policy(case, monkeypatch):
    c = case
    captured = []
    monkeypatch.setattr(worker, "run_in_worker_runtime", captured.append)
    worker.monitor_judge_drift.run()
    c.generate.side_effect = [response("PASS"), response("REJECT")]
    await captured[0](c.factory)
    assert c.generate.await_count == 2
    monkeypatch.setenv(
        worker.ENV, "[" + c.binding.model_dump_json() + "," + c.binding.model_dump_json() + "]"
    )
    with pytest.raises(AgentHubError):
        worker.monitor_judge_drift.run()
    assert len(captured) == 1


@pytest.mark.asyncio
async def test_drift_batch_uses_one_policy_and_rejects_partial_verification(monkeypatch):
    a, b = uuid4(), uuid4()
    bindings = [
        worker.DriftBinding(
            workspace_id=wid, actor_id=uuid4(), run_id=uuid4(), report_hash="b" * 64, max_samples=2
        )
        for wid in (a, b, a)
    ]
    monkeypatch.setenv(
        worker.ENV, "[" + ",".join(item.model_dump_json() for item in bindings) + "]"
    )
    batch = worker.DriftBatch()
    monkeypatch.setenv(worker.ENV, "[]")
    checks = AsyncMock(side_effect=["SKIPPED", RuntimeError("private"), "CALIBRATED"])
    monkeypatch.setattr(worker, "recheck", checks)
    with pytest.raises(RuntimeError, match="ownership"):
        await batch(None, verified_workspaces=frozenset({a}))
    checks.assert_not_awaited()
    with pytest.raises(RuntimeError, match="1 calibration drift checks require attention"):
        await batch(None, verified_workspaces=frozenset({a, b}))
    assert [call.args[1] for call in checks.await_args_list] == bindings
