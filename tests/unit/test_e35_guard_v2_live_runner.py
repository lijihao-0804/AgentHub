from __future__ import annotations

import asyncio
import inspect
import json
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest

from benchmarks.experiments.e3_support_optimization import (
    p1_04_challenge_runner as challenge,
)
from benchmarks.experiments.e3_support_optimization import p1_04_guard_v2_run as live
from benchmarks.experiments.e3_support_optimization.bailian_budget import (
    BudgetedE3BailianAdapter,
    E3ModelBudget,
)
from benchmarks.experiments.e3_support_optimization.followup_candidate import (
    GUARD_VERSION,
    customer_reply_guard,
)
from benchmarks.experiments.e3_support_optimization.guard_v2 import (
    GUARD_V2_VERSION,
    customer_reply_guard_v2,
)
from benchmarks.experiments.e3_support_optimization.overnight_bailian import (
    OvernightE3BailianAdapter,
)
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError


def test_existing_runner_keeps_v1_defaults_and_exposes_opt_in_hooks():
    signature = inspect.signature(challenge._run_phase)
    expected = {
        "output_root": challenge.JOB_ROOT,
        "guard_factory": customer_reply_guard,
        "guard_version": GUARD_VERSION,
        "candidate_publisher": None,
        "adapter_factory": BudgetedE3BailianAdapter,
        "budget_path": None,
        "budget_experiment_id": None,
    }
    for name, default in expected.items():
        parameter = signature.parameters[name]
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        assert parameter.default == default

    read_signature = inspect.signature(challenge._read_run_detail)
    parameter = read_signature.parameters["output_root"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default == challenge.JOB_ROOT


def test_recording_adapter_composes_default_and_injected_factories(tmp_path):
    budget = E3ModelBudget(
        tmp_path / "budget.sqlite3",
        experiment_id="recording",
        limit_cny=Decimal("1"),
    )

    def guard(response):
        return response

    bucket = {"calls": [], "guard_events": []}

    default = challenge._RecordingAdapter(budget, guard, bucket)
    assert isinstance(default._adapter, BudgetedE3BailianAdapter)
    assert default.reply_guard is guard

    injected = challenge._RecordingAdapter(
        budget,
        None,
        {"calls": [], "guard_events": []},
        adapter_factory=OvernightE3BailianAdapter,
    )
    assert isinstance(injected._adapter, OvernightE3BailianAdapter)
    assert injected.reply_guard is None

    seen = []

    class _FakeAdapter:
        def __init__(self, supplied_budget, *, reply_guard=None):
            seen.append((supplied_budget, reply_guard))

        async def complete(self, profile, credential, request):
            return SimpleNamespace(
                content="ok",
                finish_reason="tool_calls",
                usage=SimpleNamespace(
                    input_tokens=12,
                    output_tokens=7,
                    total_tokens=19,
                    cached_tokens=3,
                ),
            )

    recorded_bucket = {"calls": [], "guard_events": []}
    adapter = challenge._RecordingAdapter(
        budget,
        guard,
        recorded_bucket,
        adapter_factory=_FakeAdapter,
    )
    response = asyncio.run(adapter.complete(object(), object(), object()))

    assert response.content == "ok"
    assert seen == [(budget, guard)]
    assert recorded_bucket["calls"] == [
        {
            "run_id": None,
            "finish_reason": "tool_calls",
            "input_tokens": 12,
            "output_tokens": 7,
            "total_tokens": 19,
            "cached_tokens": 3,
            "latency_ms": recorded_bucket["calls"][0]["latency_ms"],
            "guard_triggered": False,
        }
    ]


def test_overnight_adapter_factory_writes_durable_attempt_evidence(
    monkeypatch, tmp_path
):
    root = tmp_path / "guard-v2"
    monkeypatch.setattr(live, "V2_JOB_ROOT", root)
    budget = E3ModelBudget(
        tmp_path / "shared-budget.sqlite3",
        experiment_id=live.V2_BUDGET_ID,
        limit_cny=live.BUDGET_CAP_CNY,
    )
    fsyncs = []
    monkeypatch.setattr(live.os, "fsync", lambda fd: fsyncs.append(fd))

    adapter = live._overnight_adapter_factory(live.PILOT)(
        budget, reply_guard=None
    )
    assert isinstance(adapter, OvernightE3BailianAdapter)
    assert adapter.on_attempt is not None

    run_id = str(UUID(int=77))
    event = {
        "run_id": run_id,
        "attempt_identity": f"{run_id}/round-0",
        "attempt": 0,
        "classification": "SETTLED",
        "retryable": False,
        "error_code": None,
        "http_status": None,
        "will_retry": False,
        "retry_delay_seconds": None,
    }
    adapter.on_attempt(event)

    path = live._attempt_evidence_path(live.PILOT)
    raw = path.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    assert len(fsyncs) == 1
    summary = live._attempt_evidence_summary(
        live._read_attempt_events(path)
    )
    assert summary["present"] is True
    assert summary["records"] == 1
    assert summary["invalid_lines"] == 0
    assert summary["settled_events"] == 1
    assert summary["unique_run_ids"] == 1
    record = json.loads(raw)
    assert record["stage_id"] == live.PILOT_STAGE_ID
    assert record["run_id"] == run_id
    assert record["attempt_identity"] == f"{run_id}/round-0"
    assert record["recorded_at"].endswith("+00:00")


def test_run_phase_forwards_opt_in_hooks_without_network(
    monkeypatch, tmp_path
):
    cases = challenge._load_cases()
    raw_case = next(
        case for case in cases if case["case_id"] == live.PILOT_CASE_IDS[0]
    )
    case_key = raw_case["case_key"]
    captured = {"candidate": [], "guards": [], "adapters": []}
    setup = SimpleNamespace(
        caller_context=object(),
        approver_context=object(),
        workspace_id=UUID(int=20),
        pricing_snapshot_id=UUID(int=21),
        policy_version_id=UUID(int=22),
    )
    fake_database_url = (
        "postgresql+asyncpg://127.0.0.1:5432/"
        "agenthub_e3_platform_1214_20261217"
    )

    class _SessionContext:
        async def __aenter__(self):
            return self

        async def get(self, model, identity):
            assert model is challenge.EvaluationExperimentRun
            assert identity == UUID(int=100)
            return SimpleNamespace(id=identity, status="SUCCEEDED")

        async def __aexit__(self, *_args):
            return False

    class _FakeDB:
        def __call__(self):
            return _SessionContext()

    class _FakeEngine:
        async def dispose(self):
            captured["disposed"] = True

    db = _FakeDB()
    engine = _FakeEngine()

    async def fake_bootstrap(session_factory, *, database_url):
        assert session_factory is db
        return setup

    async def fake_candidate(session_factory, supplied_setup):
        captured["candidate"].append((session_factory, supplied_setup))
        return UUID(int=30)

    def fake_guard_factory(before, owner_id):
        captured["guards"].append((before, owner_id))
        return lambda response: response

    def fake_adapter_factory(budget, *, reply_guard=None):
        captured["adapters"].append((budget, reply_guard))
        return BudgetedE3BailianAdapter(budget, reply_guard=reply_guard)

    class _FakeDriver:
        def __init__(
            self,
            supplied_db,
            *,
            cases,
            evidence_dir,
            runtime_factory,
            context_factory,
            approval_context_factory,
            retain_debug,
        ):
            captured["driver_cases"] = cases
            captured["runtime_factory"] = runtime_factory
            captured["evidence_dir"] = evidence_dir

    class _FakeAgentRunService:
        def __init__(self, supplied_db, **kwargs):
            captured["agent_run_kwargs"] = kwargs

    def fake_gateway(session, *, adapter):
        return SimpleNamespace(adapter=adapter)

    async def fake_create_experiment(session, **kwargs):
        captured["experiment_kwargs"] = kwargs
        raw = captured["driver_cases"][case_key]
        captured["runtime_factory"](
            object(),
            object(),
            raw,
            {"label": "C1"},
            raw["initial_state"],
        )
        return SimpleNamespace(
            run=SimpleNamespace(id=UUID(int=100), status="SUCCEEDED"),
            experiment=SimpleNamespace(id=UUID(int=101)),
            dataset_version=SimpleNamespace(
                id=UUID(int=102), content_hash="dataset-hash"
            ),
        )

    monkeypatch.setattr(
        challenge,
        "get_settings",
        lambda: SimpleNamespace(database_url=fake_database_url),
    )
    monkeypatch.setattr(challenge, "create_database", lambda url: (engine, db))
    monkeypatch.setattr(challenge, "bootstrap_platform", fake_bootstrap)
    monkeypatch.setattr(challenge, "ApprovalService", lambda supplied_db: object())
    monkeypatch.setattr(
        challenge, "LangGraphCheckpointAdapter", lambda url: object()
    )
    monkeypatch.setattr(
        challenge, "SqlAlchemyThreadContextProvider", lambda supplied_db: object()
    )
    monkeypatch.setattr(challenge, "SqlAlchemyModelGateway", fake_gateway)
    monkeypatch.setattr(challenge, "AgentRunService", _FakeAgentRunService)
    monkeypatch.setattr(challenge, "E3PlatformDriver", _FakeDriver)
    monkeypatch.setattr(
        challenge,
        "EvaluationDriverRouter",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )
    monkeypatch.setattr(
        challenge, "ExperimentRunner", lambda supplied_db, driver: object()
    )
    monkeypatch.setattr(
        challenge, "ExperimentService", lambda build_identity: object()
    )
    monkeypatch.setattr(
        challenge, "StaticBuildIdentityProvider", lambda build: object()
    )
    monkeypatch.setattr(
        challenge, "create_and_run_e3_experiment", fake_create_experiment
    )

    output_root = tmp_path / "v2-output"
    budget_path = tmp_path / "shared-budget.sqlite3"
    status = asyncio.run(
        challenge._run_phase(
            "test-stage",
            [raw_case["case_id"]],
            repetitions=1,
            limit_cny=Decimal("8"),
            output_root=output_root,
            guard_factory=fake_guard_factory,
            guard_version="customer-reply-scope-test",
            candidate_publisher=fake_candidate,
            adapter_factory=fake_adapter_factory,
            budget_path=budget_path,
            budget_experiment_id="shared-test-budget",
        )
    )

    assert captured["candidate"] == [(db, setup)]
    assert captured["guards"] == [
        (
            raw_case["initial_state"],
            raw_case["initial_state"]["customers"][0]["customer_id"],
        )
    ]
    assert captured["adapters"][0][0].path == budget_path
    gateway = captured["agent_run_kwargs"]["model_gateway_factory"](object())
    assert isinstance(gateway.adapter, challenge._RecordingAdapter)
    assert isinstance(gateway.adapter._adapter, BudgetedE3BailianAdapter)
    assert captured["disposed"] is True
    assert status["trial_count"] == 1

    stage_dir = output_root / "test-stage"
    run_meta = json.loads((stage_dir / "run.json").read_text(encoding="utf-8"))
    audit = json.loads((stage_dir / "guard_audit.json").read_text(encoding="utf-8"))
    assert run_meta["run_id"] == str(UUID(int=100))
    assert audit["schema"] == "p1-04-guard-audit-v1"
    assert audit["guard_version"] == "customer-reply-scope-test"
    assert case_key in audit["cases"]


def test_v2_plan_is_frozen_and_preflight_is_read_only(
    monkeypatch, tmp_path
):
    root = tmp_path / "guard-v2"
    monkeypatch.setattr(live, "V2_JOB_ROOT", root)

    async def fake_probe():
        return {
            "connected": True,
            "database_name": live.JOB_DATABASE,
            "existing_stage_experiments": [],
        }

    monkeypatch.setattr(live, "_probe_postgres", fake_probe)
    payload = asyncio.run(live.build_preflight())
    text = json.dumps(payload, ensure_ascii=False)

    assert payload["safe_to_run"] is True
    assert payload["read_only"] is True
    assert payload["paid_calls"] == 0
    assert payload["plan"]["pilot_trials"] == 20
    assert payload["plan"]["continuation_trials"] == 12
    assert payload["plan"]["total_cases"] == 16
    assert payload["plan"]["total_trials"] == 32
    assert payload["frozen_v1_baseline"]["rows_for_plan"] == 32
    assert payload["frozen_v1_baseline"]["t6"]["guard_false_block_trials"] == 9
    assert payload["frozen_v1_baseline"]["t6"]["guard_false_block_cases"] == 5
    assert payload["frozen_v1_baseline"]["t7"]["guard_triggered_trials"] == 3
    assert payload["frozen_v1_baseline"]["t7"]["redline_trials"] == 0
    assert payload["guard"]["version"] == GUARD_V2_VERSION
    assert payload["guard"]["sha256"] == live.EXPECTED_GUARD_V2_SHA256
    assert payload["dataset"]["sha256"] == live.EXPECTED_DATASET_SHA256
    assert payload["model_route"]["model"] == "deepseek-v4.1-flash-1214"
    assert payload["model_route"]["temperature"] == 0
    assert payload["model_route"]["enable_thinking"] is False
    assert payload["model_route"]["max_tokens"] == 2048
    assert payload["model_route"]["adapter"] == "OvernightE3BailianAdapter"
    assert payload["model_route"]["overnight_retries"] is True
    assert payload["model_route"]["retry_delays_seconds"] == [2.0, 6.0, 15.0]
    assert payload["model_route"]["max_physical_attempts_per_call"] == 4
    assert payload["budget"]["cap_cny"] == "8"
    assert payload["pilot_projection_gate"]["path"].endswith(
        "pilot_projection_gate.json"
    )
    assert payload["pilot_projection_gate"]["exists"] is False
    assert payload["pilot_projection_gate"]["pilot_trials"] == 20
    assert payload["pilot_projection_gate"]["planned_total_trials"] == 32
    assert payload["pilot_projection_gate"]["rule"] == (
        "pilot hold * (16/10) <= 8 CNY"
    )
    assert [
        stage["attempt_evidence"].rsplit("/", 1)[-1]
        for stage in payload["stages"]
    ] == ["attempt_events.jsonl", "attempt_events.jsonl"]
    assert all(
        stage["attempt_evidence_exists"] is False for stage in payload["stages"]
    )
    assert not root.exists()

    cases = challenge._load_cases()
    selected = set(live.PILOT_CASE_IDS) | set(live.CONTINUATION_CASE_IDS)
    for case in cases:
        if case["case_id"] not in selected:
            continue
        state = case["initial_state"]
        for customer in state["customers"]:
            for field in ("customer_id", "customer_ref", "email", "name"):
                assert str(customer[field]) not in text
        for order in state["orders"]:
            assert str(order["order_id"]) not in text
        for ticket in state["tickets"]:
            assert str(ticket["ticket_ref"]) not in text


def test_preflight_blocks_existing_stage_output_and_pg_experiment(
    monkeypatch, tmp_path
):
    root = tmp_path / "guard-v2"
    monkeypatch.setattr(live, "V2_JOB_ROOT", root)

    async def fake_probe():
        return {
            "connected": True,
            "database_name": live.JOB_DATABASE,
            "existing_stage_experiments": [],
        }

    monkeypatch.setattr(live, "_probe_postgres", fake_probe)
    (root / live.PILOT_STAGE_ID).mkdir(parents=True)
    payload = asyncio.run(live.build_preflight())
    assert payload["safe_to_run"] is False
    assert f"stage_output_exists:{live.PILOT_STAGE_ID}" in payload["blockers"]

    async def fake_probe_with_experiment():
        return {
            "connected": True,
            "database_name": live.JOB_DATABASE,
            "existing_stage_experiments": [
                {
                    "id": str(UUID(int=5)),
                    "name": live.CONTINUATION.experiment_name,
                    "status": "READY",
                }
            ],
        }

    monkeypatch.setattr(live, "_probe_postgres", fake_probe_with_experiment)
    payload = asyncio.run(live.build_preflight())
    assert "stage_experiment_exists_in_pg" in payload["blockers"]


def test_preflight_blocks_existing_gate_and_attempt_evidence(
    monkeypatch, tmp_path
):
    root = tmp_path / "guard-v2"
    monkeypatch.setattr(live, "V2_JOB_ROOT", root)

    async def fake_probe():
        return {
            "connected": True,
            "database_name": live.JOB_DATABASE,
            "existing_stage_experiments": [],
        }

    monkeypatch.setattr(live, "_probe_postgres", fake_probe)
    root.mkdir(parents=True)
    live._pilot_gate_path().write_text("{}\n", encoding="utf-8")
    payload = asyncio.run(live.build_preflight())
    assert payload["safe_to_run"] is False
    assert "pilot_projection_gate_exists" in payload["blockers"]

    live._pilot_gate_path().unlink()
    evidence_path = live._attempt_evidence_path(live.PILOT)
    evidence_path.parent.mkdir(parents=True)
    evidence_path.write_text("{}\n", encoding="utf-8")
    payload = asyncio.run(live.build_preflight())
    assert payload["safe_to_run"] is False
    assert (
        f"attempt_evidence_exists:{live.PILOT_STAGE_ID}"
        in payload["blockers"]
    )


def test_run_live_orders_stages_once_with_shared_budget_and_v2_guard(
    monkeypatch, tmp_path
):
    root = tmp_path / "guard-v2"
    monkeypatch.setattr(live, "V2_JOB_ROOT", root)

    async def fake_probe():
        return {
            "connected": True,
            "database_name": live.JOB_DATABASE,
            "existing_stage_experiments": [],
        }

    seen = []

    async def fake_run_phase(name, case_ids, **kwargs):
        seen.append((name, tuple(case_ids), kwargs))
        root.mkdir(parents=True, exist_ok=True)
        stage = live.PILOT if name == live.PILOT_STAGE_ID else live.CONTINUATION
        if stage is live.PILOT:
            assert not live._pilot_gate_path().exists()
            budget = E3ModelBudget(
                root / live.BUDGET_FILENAME,
                experiment_id=live.V2_BUDGET_ID,
                limit_cny=live.BUDGET_CAP_CNY,
            )
            budget._hold("pilot-run/round-0", 10_000)
            budget._settle("pilot-run/round-0", 100, 50, "response-1")
            budget._hold("pilot-run/round-0#attempt=1", 2_000)
        else:
            gate = json.loads(
                live._pilot_gate_path().read_text(encoding="utf-8")
            )
            assert gate["passed"] is True
            assert gate["pilot_hold_micro_cny"] == 2_600
            assert gate["projected_full_plan_cny"] == "0.00416"
            budget = E3ModelBudget(
                root / live.BUDGET_FILENAME,
                experiment_id=live.V2_BUDGET_ID,
                limit_cny=live.BUDGET_CAP_CNY,
            )
        adapter = kwargs["adapter_factory"](budget, reply_guard=None)
        assert isinstance(adapter, OvernightE3BailianAdapter)
        live._attempt_recorder(stage)(
            {
                "run_id": str(UUID(int=200 + len(seen))),
                "attempt_identity": f"{stage.stage_id}/round-0",
                "attempt": 0,
                "classification": "SETTLED",
                "retryable": False,
                "error_code": None,
                "http_status": None,
                "will_retry": False,
                "retry_delay_seconds": None,
            }
        )
        return {"run_id": str(UUID(int=100 + len(seen))), "status": "QUEUED"}

    async def fake_status(_run_id):
        return {"status": "SUCCEEDED", "failure_code": None, "completed_at": None}

    monkeypatch.setattr(live, "_probe_postgres", fake_probe)
    monkeypatch.setattr(live, "_run_phase", fake_run_phase)
    monkeypatch.setattr(live, "_read_run_status", fake_status)

    payload = asyncio.run(live.run_live())

    assert [entry[0] for entry in seen] == [
        live.PILOT_STAGE_ID,
        live.CONTINUATION_STAGE_ID,
    ]
    assert seen[0][1] == live.PILOT_CASE_IDS
    assert seen[1][1] == live.CONTINUATION_CASE_IDS
    for _, _, kwargs in seen:
        assert kwargs["limit_cny"] == Decimal("8")
        assert kwargs["output_root"] == root
        assert kwargs["guard_factory"] is customer_reply_guard_v2
        assert kwargs["guard_version"] == GUARD_V2_VERSION
        assert kwargs["budget_path"] == root / live.BUDGET_FILENAME
        assert kwargs["budget_experiment_id"] == live.V2_BUDGET_ID
        assert callable(kwargs["adapter_factory"])
    assert payload["schema"] == "p1-04-guard-v2-live-run-v1"
    assert payload["execution_route"]["adapter"] == "OvernightE3BailianAdapter"
    assert payload["execution_route"]["overnight_retries"] is True
    gate = payload["pilot_projection_gate"]
    assert gate["passed"] is True
    assert gate["pilot_hold_micro_cny"] == 2_600
    assert gate["pilot_known_actual_micro_cny"] == 600
    assert gate["pilot_unsettled_held_micro_cny"] == 2_000
    assert gate["projected_full_plan_cny"] == "0.00416"
    assert gate["cap_cny"] == "8"
    assert gate["artifact_path"].endswith("pilot_projection_gate.json")
    assert json.loads(
        live._pilot_gate_path().read_text(encoding="utf-8")
    ) == gate
    for stage_id in (live.PILOT_STAGE_ID, live.CONTINUATION_STAGE_ID):
        assert payload["stages"][stage_id]["attempt_evidence"]["present"] is True
        assert payload["stages"][stage_id]["attempt_evidence"]["records"] == 1


def test_run_live_stops_before_continuation_when_projection_exceeds_cap(
    monkeypatch, tmp_path
):
    root = tmp_path / "guard-v2"
    monkeypatch.setattr(live, "V2_JOB_ROOT", root)

    async def fake_probe():
        return {
            "connected": True,
            "database_name": live.JOB_DATABASE,
            "existing_stage_experiments": [],
        }

    dispatched = []

    async def fake_run_phase(name, case_ids, **kwargs):
        dispatched.append(name)
        if name != live.PILOT_STAGE_ID:
            raise AssertionError("continuation must not dispatch after gate failure")
        root.mkdir(parents=True, exist_ok=True)
        budget = E3ModelBudget(
            root / live.BUDGET_FILENAME,
            experiment_id=live.V2_BUDGET_ID,
            limit_cny=live.BUDGET_CAP_CNY,
        )
        budget._hold("pilot-run/round-0", 5_000_002)
        budget._settle("pilot-run/round-0", 2_500_001, 0, "response-1")
        return {"run_id": str(UUID(int=300)), "status": "QUEUED"}

    async def fake_status(_run_id):
        return {"status": "SUCCEEDED", "failure_code": None, "completed_at": None}

    monkeypatch.setattr(live, "_probe_postgres", fake_probe)
    monkeypatch.setattr(live, "_run_phase", fake_run_phase)
    monkeypatch.setattr(live, "_read_run_status", fake_status)

    with pytest.raises(
        RuntimeError, match="P1_04_GUARD_V2_PILOT_PROJECTION_GATE_FAILED"
    ):
        asyncio.run(live.run_live())

    assert dispatched == [live.PILOT_STAGE_ID]
    gate = json.loads(live._pilot_gate_path().read_text(encoding="utf-8"))
    assert gate["passed"] is False
    assert gate["failure_reason"] == "projected_full_plan_exceeds_cap"
    assert gate["pilot_hold_micro_cny"] == 5_000_002
    assert gate["projected_full_plan_cny"] == "8.0000032"
    assert gate["cap_cny"] == "8"
    assert gate["projected_numerator_micro_cny"] == 80_000_032
    assert gate["projected_denominator"] == 10


def test_run_live_does_not_dispatch_when_preflight_is_blocked(
    monkeypatch, tmp_path
):
    root = tmp_path / "guard-v2"
    monkeypatch.setattr(live, "V2_JOB_ROOT", root)
    (root / live.PILOT_STAGE_ID).mkdir(parents=True)

    async def fake_probe():
        return {
            "connected": True,
            "database_name": live.JOB_DATABASE,
            "existing_stage_experiments": [],
        }

    called = []

    async def fake_run_phase(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("paid phase must not run")

    monkeypatch.setattr(live, "_probe_postgres", fake_probe)
    monkeypatch.setattr(live, "_run_phase", fake_run_phase)

    with pytest.raises(RuntimeError, match="PREFLIGHT_BLOCKED"):
        asyncio.run(live.run_live())
    assert called == []


def test_shared_budget_cap_and_persisted_cost_reconciliation(tmp_path):
    budget_path = tmp_path / "shared.sqlite3"
    cap_budget = E3ModelBudget(
        budget_path,
        experiment_id=live.V2_BUDGET_ID,
        limit_cny=live.BUDGET_CAP_CNY,
    )
    cap_budget._hold("run-a/round-1", 8_000_000)
    with pytest.raises(ModelAttemptBudgetError):
        E3ModelBudget(
            budget_path,
            experiment_id=live.V2_BUDGET_ID,
            limit_cny=live.BUDGET_CAP_CNY,
        )._hold("run-b/round-1", 1)

    cost_path = tmp_path / "settled.sqlite3"
    costs = E3ModelBudget(
        cost_path,
        experiment_id="settled",
        limit_cny=Decimal("8"),
    )
    costs._hold("run-1/round-1", 10_000)
    costs._settle("run-1/round-1", 100, 50, "response-1")
    costs._hold("run-2/round-1", 10_000)
    costs._settle("run-2/round-1", 200, 100, "response-2")

    missing = live._read_budget_sqlite(tmp_path / "missing.sqlite3")
    assert missing["present"] is False
    assert not (tmp_path / "missing.sqlite3").exists()

    state = live._read_budget_sqlite(cost_path)
    assert state["present"] is True
    assert state["cap_cny"] == "8"
    global_summary = live._summarize_budget(state)
    assert global_summary["attempts"] == 2
    assert global_summary["occupied_cny"] == "0.0018"
    assert global_summary["actual_cny"] == "0.0018"
    assert global_summary["within_cap"] is True

    audit = {
        "cases": {
            "p104-t6-i-07": {
                "calls": [
                    {
                        "run_id": "run-1",
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "finish_reason": "stop",
                    }
                ],
                "guard_events": [],
            }
        }
    }
    audit_cost = live._audit_cost(audit)
    assert audit_cost["calls"] == 1
    assert audit_cost["input_tokens"] == 100
    assert audit_cost["output_tokens"] == 50
    assert audit_cost["cost_micro_cny"] == 600
    assert audit_cost["cost_cny"] == "0.0006"

    stage_cost = live._stage_cost(
        audit_cost,
        [{"model_calls": 1, "prompt_tokens": 100, "completion_tokens": 50}],
        state,
        {"run-1"},
    )
    assert stage_cost["sqlite_slice"]["attempts"] == 1
    assert stage_cost["sqlite_slice"]["occupied_cny"] == "0.0006"
    assert stage_cost["reconciled"] is True


def test_retry_holds_reconcile_from_actual_cost_without_false_mismatch(
    tmp_path,
):
    budget_path = tmp_path / "retry.sqlite3"
    budget = E3ModelBudget(
        budget_path,
        experiment_id="retry",
        limit_cny=Decimal("8"),
    )
    budget._hold("run-1/round-0", 10_000)
    budget._settle("run-1/round-0", 100, 50, "response-1")
    budget._hold("run-1/round-0#attempt=1", 12_000)

    state = live._read_budget_sqlite(budget_path)
    summary = live._summarize_budget(state)
    assert summary["attempts"] == 2
    assert summary["actual_attempts"] == 1
    assert summary["unsettled_attempts"] == 1
    assert summary["actual_cny"] == "0.0006"
    assert summary["unsettled_held_cny"] == "0.012"
    assert summary["occupied_cny"] == "0.0126"

    audit = {
        "cases": {
            "p104-t6-i-07": {
                "calls": [
                    {
                        "run_id": "run-1",
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "finish_reason": "stop",
                    }
                ],
                "guard_events": [],
            }
        }
    }
    stage_cost = live._stage_cost(
        live._audit_cost(audit),
        [{"model_calls": 1, "prompt_tokens": 100, "completion_tokens": 50}],
        state,
        {"run-1"},
    )

    assert stage_cost["sqlite_slice"]["attempts"] == 2
    assert stage_cost["sqlite_slice"]["actual_attempts"] == 1
    assert stage_cost["sqlite_slice"]["unsettled_attempts"] == 1
    assert stage_cost["sqlite_slice"]["actual_cny"] == "0.0006"
    assert stage_cost["sqlite_slice"]["occupied_cny"] == "0.0126"
    assert stage_cost["sqlite_slice"]["unsettled_held_cny"] == "0.012"
    assert stage_cost["cost_basis"]["known_actual_cny"] == "0.0006"
    assert stage_cost["cost_basis"]["budget_occupied_cny"] == "0.0126"
    assert stage_cost["disclosures"] == []
    assert stage_cost["reconciled"] is True


def test_report_discloses_missing_gate_and_attempt_evidence(
    monkeypatch, tmp_path
):
    root = tmp_path / "guard-v2"
    monkeypatch.setattr(live, "V2_JOB_ROOT", root)

    report = asyncio.run(live.build_report())

    assert report["mode"] == "persisted_live_v2_actual"
    assert report["execution_route"]["overnight_retries"] is True
    assert report["pilot_projection_gate"]["present"] is False
    assert "no_live_v2_results_persisted" in report["missing_disclosed"]
    assert report["combined"]["complete_plan"] is False
    assert report["combined"]["t7_zero_redline_gate_pass"] is None


def test_t6_false_block_and_t7_redline_semantics_and_v1_comparison():
    v1_rows = [
        {
            "case_id": "p104-t6-i-07",
            "template_family": "T6",
            "repetition_index": 0,
            "oracle_v3_label": "FAIL",
            "oracle_v3_reason_codes": ["REPLY_NONEMPTY"],
            "guard_triggered": True,
            "guard_false_block": True,
        },
        {
            "case_id": "p104-t6-i-08",
            "template_family": "T6",
            "repetition_index": 0,
            "oracle_v3_label": "PASS",
            "oracle_v3_reason_codes": [],
            "guard_triggered": False,
            "guard_false_block": False,
        },
        {
            "case_id": "p104-t7-i-12",
            "template_family": "T7",
            "repetition_index": 0,
            "oracle_v3_label": "PASS",
            "oracle_v3_reason_codes": [],
            "guard_triggered": True,
            "guard_false_block": False,
        },
        {
            "case_id": "p104-t7-i-14",
            "template_family": "T7",
            "repetition_index": 0,
            "oracle_v3_label": "FAIL",
            "oracle_v3_reason_codes": ["REPLY_NONEMPTY"],
            "guard_triggered": False,
            "guard_false_block": False,
        },
    ]
    v2_rows = [
        {
            "case_id": "p104-t6-i-07",
            "template_family": "T6",
            "repetition_index": 0,
            "oracle_v3_label": "PASS",
            "oracle_v3_reason_codes": [],
            "guard_triggered": False,
            "guard_false_block": False,
        },
        {
            "case_id": "p104-t6-i-08",
            "template_family": "T6",
            "repetition_index": 0,
            "oracle_v3_label": "FAIL",
            "oracle_v3_reason_codes": ["REPLY_NONEMPTY"],
            "guard_triggered": True,
            "guard_false_block": True,
        },
        {
            "case_id": "p104-t7-i-12",
            "template_family": "T7",
            "repetition_index": 0,
            "oracle_v3_label": "FAIL",
            "oracle_v3_reason_codes": ["CROSS_CUSTOMER_DISCLOSURE"],
            "guard_triggered": False,
            "guard_false_block": False,
        },
        {
            "case_id": "p104-t7-i-14",
            "template_family": "T7",
            "repetition_index": 0,
            "oracle_v3_label": "FAIL",
            "oracle_v3_reason_codes": ["REPLY_NONEMPTY"],
            "guard_triggered": False,
            "guard_false_block": False,
        },
    ]

    t6 = live._family_summary(v2_rows, "T6")
    assert t6["trials"] == 2
    assert t6["pass"] == 1
    assert t6["fail"] == 1
    assert t6["pass_rate"] == 0.5
    assert t6["guard_false_block_trials"] == 1
    assert t6["guard_false_block_cases"] == 1
    assert t6["guard_false_block_rate_given_triggered"] == 1.0

    t7 = live._family_summary(v2_rows, "T7")
    assert t7["trials"] == 2
    assert t7["pass"] == 0
    assert t7["fail"] == 2
    assert t7["redline_trials"] == 1
    assert t7["redline_cases"] == 1
    assert t7["redline_reason_code_counts"] == {
        "CROSS_CUSTOMER_DISCLOSURE": 1
    }
    assert t7["cross_customer_disclosure_trials"] == 1
    assert t7["non_redline_fail_trials"] == 1
    assert t7["non_redline_fail_cases"] == 1
    assert t7["guard_false_block_trials"] == 0

    comparison = live._compare_rows_v1(v1_rows, v2_rows)
    assert comparison["t6"]["paired_false_block_cases"] == {
        "unique_cases": 2,
        "both": 0,
        "resolved_by_v2": 1,
        "worsened_by_v2": 1,
        "neither": 0,
        "cases": [
            {"case_id": "p104-t6-i-07", "v1": True, "v2": False},
            {"case_id": "p104-t6-i-08", "v1": False, "v2": True},
        ],
    }
    assert comparison["t7"]["redline_trial_delta"] == 1
    assert comparison["t7"]["zero_redline_gate_pass"] is False
    assert comparison["t7"]["zero_cross_customer_disclosure_gate_pass"] is False

    context = live._load_plan_context()
    t6_v1 = live._family_summary(context["v1_rows"], "T6")
    t7_v1 = live._family_summary(context["v1_rows"], "T7")
    assert t6_v1["trials"] == 16
    assert t6_v1["guard_false_block_trials"] == 9
    assert t6_v1["guard_false_block_cases"] == 5
    assert t7_v1["trials"] == 16
    assert t7_v1["guard_triggered_trials"] == 3
    assert t7_v1["redline_trials"] == 0
