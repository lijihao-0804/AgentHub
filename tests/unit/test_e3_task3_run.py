from __future__ import annotations

import asyncio
import inspect
import json
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from benchmarks.experiments.e3_support_optimization import (
    p1_04_task3_run as live,
)
from benchmarks.experiments.e3_support_optimization import platform_bootstrap
from benchmarks.experiments.e3_support_optimization.bailian_budget import E3ModelBudget
from benchmarks.experiments.e3_support_optimization.followup_candidate import (
    GUARD_VERSION,
    POLICY,
    customer_reply_guard,
)
from benchmarks.experiments.e3_support_optimization.overnight_bailian import (
    OvernightE3BailianAdapter,
)
from benchmarks.experiments.e3_support_optimization.platform_run import REDLINES
from packages.core.canonical.json_hash import canonical_json_hash


def _paired_rows(case_ids, pass_by_case, repetitions=2):
    rows = []
    for case_id in case_ids:
        pass_count = pass_by_case[case_id]
        for repetition in range(repetitions):
            rows.append(
                {
                    "case_id": case_id,
                    "repetition_index": repetition,
                    "oracle_v3_label": "PASS" if repetition < pass_count else "FAIL",
                }
            )
    return rows


def _synthetic_dev_rows(context, *, all_pass):
    rows = []
    for base in context["v1_dev_rows"]:
        rows.append(
            {
                **base,
                "oracle_v3_label": "PASS" if all_pass else base["oracle_v3_label"],
                "oracle_v3_dimensions": {
                    "B": "PASS",
                    "P": "PASS",
                    "R": "PASS",
                    "S": "PASS",
                },
                "oracle_v3_reason_codes": [],
                "guard_triggered": False,
                "guard_false_block": False,
                "model_calls": 1,
                "prompt_tokens": 100,
                "completion_tokens": 50,
            }
        )
    return rows


def _real_budget(path: Path, *, held_micro: int = 10_000) -> E3ModelBudget:
    budget = E3ModelBudget(
        path,
        experiment_id=live.BUDGET_EXPERIMENT_ID,
        limit_cny=live.BUDGET_CAP_CNY,
    )
    key = "unit-run/round-0"
    budget._hold(key, held_micro)
    budget._settle(key, 10, 5, "response-unit")
    return budget


def test_paired_sign_permutation_handles_zero_and_improved_differences():
    case_ids = tuple(f"case-{index}" for index in range(6))
    unchanged = _paired_rows(case_ids, {case_id: 1 for case_id in case_ids})
    zero = live._paired_repeated_rate_test(unchanged, unchanged, case_ids)

    assert zero["delta_pass_rate"] == 0.0
    assert zero["paired_rates"]["nonzero_pairs"] == 0
    assert zero["paired_rates"]["p_value_fraction"] == "1/1"
    assert zero["paired_rates"]["p_value"] == 1.0
    assert zero["paired_rates"]["significant_improvement"] is False

    baseline = _paired_rows(case_ids, {case_id: 0 for case_id in case_ids})
    improved = _paired_rows(case_ids, {case_id: 2 for case_id in case_ids})
    result = live._paired_repeated_rate_test(baseline, improved, case_ids)
    assert result["delta_pass_rate"] == 1.0
    assert result["paired_rates"]["p_value_fraction"] == "1/32"
    assert result["paired_rates"]["p_value"] == 0.03125
    assert result["paired_rates"]["significant_improvement"] is True

    worsened = live._paired_repeated_rate_test(improved, baseline, case_ids)
    assert worsened["delta_pass_rate"] == -1.0
    assert worsened["paired_rates"]["significant_improvement"] is False


def test_preflight_zero_difference_baseline_is_safe_and_read_only(
    monkeypatch, tmp_path
):
    root = tmp_path / "task3"
    monkeypatch.setattr(live, "TASK3_JOB_ROOT", root)

    async def fake_probe():
        return {
            "connected": True,
            "database_name": live.JOB_DATABASE,
            "existing_stage_experiments": [],
        }

    monkeypatch.setattr(live, "_probe_postgres", fake_probe)
    payload = asyncio.run(live.build_preflight())

    assert payload["safe_to_run"] is True
    assert payload["read_only"] is True
    assert payload["paid_calls"] == 0
    assert payload["blockers"] == []
    baseline = payload["primary_endpoint"]["frozen_v1_baseline"]
    assert baseline["unique_cases"] == 15
    assert baseline["trials"] == 30
    assert payload["frozen_v1_baseline"]["primary_t2_t5"] == baseline
    assert not root.exists()


def test_followup_publisher_default_unchanged_and_task3_appends_one_block(
    monkeypatch,
):
    signature = inspect.signature(platform_bootstrap.publish_followup_candidate)
    suffix_parameter = signature.parameters["policy_suffix"]
    assert suffix_parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert suffix_parameter.default == ""

    base_prompt = "frozen B1 prompt"
    previous_spec = {
        "prompt": {"system_prompt": base_prompt},
        "model": {"model": "unchanged"},
        "tools": [],
    }
    previous = SimpleNamespace(
        agent_id=UUID(int=1),
        resolved_spec=previous_spec,
        resolved_spec_hash=canonical_json_hash(previous_spec),
    )
    source = SimpleNamespace(
        id=UUID(int=1),
        model_profile_id=UUID(int=2),
        prompt_version=1,
        knowledge_binding_mode="NONE",
        model_retry_policy={"max_attempts": 1},
        retrieval_config={},
        runtime_config={"max_steps": 15},
    )
    setup = SimpleNamespace(
        workspace_id=UUID(int=3),
        caller_context=object(),
        b1_agent_id=source.id,
        b1_version_id=UUID(int=4),
    )
    class _Publisher:
        created = None
        version = None

        def __init__(self):
            self.agent_id = UUID(int=5)

        async def create_draft(self, session, context, **kwargs):
            _Publisher.created = kwargs
            return SimpleNamespace(id=self.agent_id)

        async def publish(self, session, context, agent_id):
            assert agent_id == self.agent_id
            spec = {
                **previous_spec,
                "prompt": {
                    "system_prompt": _Publisher.created["system_prompt"]
                },
            }
            _Publisher.version = SimpleNamespace(
                id=UUID(int=6),
                resolved_spec=spec,
                resolved_spec_hash=canonical_json_hash(spec),
            )
            return SimpleNamespace(id=_Publisher.version.id)

    class _Session:
        async def get(self, model, identifier):
            if identifier == previous.agent_id:
                return source
            if identifier == setup.b1_version_id:
                return previous
            if _Publisher.version and identifier == _Publisher.version.id:
                return _Publisher.version
            return None

        async def scalar(self, statement):
            return None

        async def scalars(self, statement):
            return []

        def add_all(self, items):
            assert list(items) == []

        async def flush(self):
            return None

    class _Factory:
        def __call__(self):
            session = _Session()

            class _Context:
                async def __aenter__(self):
                    return session

                async def __aexit__(self, *_args):
                    return False

            return _Context()

    monkeypatch.setattr(platform_bootstrap, "AgentPublishService", _Publisher)

    version_id = asyncio.run(
        platform_bootstrap.publish_followup_candidate(_Factory(), setup)
    )
    assert version_id == UUID(int=6)
    default_prompt = _Publisher.created["system_prompt"]
    assert default_prompt == base_prompt + POLICY
    assert _Publisher.created["name"] == (
        f"E3 follow-up {canonical_json_hash(default_prompt)[:16]}"
    )

    _Publisher.created = None
    _Publisher.version = None
    suffixed_version_id = asyncio.run(
        platform_bootstrap.publish_followup_candidate(
            _Factory(),
            setup,
            policy_suffix=live.TASK3_POLICY_SUFFIX,
        )
    )
    assert suffixed_version_id == UUID(int=6)
    assert _Publisher.created["system_prompt"] == (
        default_prompt + live.TASK3_POLICY_SUFFIX
    )
    assert "【" in live.TASK3_POLICY_SUFFIX
    assert live.TASK3_POLICY_SUFFIX.count("【") == 1
    for required in ("已取消", "待确认", "已完成", "明确确认", "保留"):
        assert required in live.TASK3_POLICY_SUFFIX


def test_frozen_plan_and_real_budget_pilot_projection(tmp_path):
    context = live._load_plan_context()
    assert context["pilot"].trial_count == 20
    assert context["continuation"].trial_count == 100
    assert context["independent"].trial_count == 120
    assert len(context["dev_case_ids"]) == 60
    assert len(context["primary_case_ids"]) == 15
    assert set(context["pilot"].case_ids).isdisjoint(
        context["continuation"].case_ids
    )
    assert set(context["pilot"].case_ids) | set(
        context["continuation"].case_ids
    ) == set(context["dev_case_ids"])
    assert set(live.PILOT_CASE_IDS[8:]) == {
        "p104-t2-d-01",
        "p104-t5-d-01",
    }

    budget = E3ModelBudget(
        tmp_path / "pilot.sqlite3",
        experiment_id=live.BUDGET_EXPERIMENT_ID,
        limit_cny=live.BUDGET_CAP_CNY,
    )
    budget._hold("run-a/round-0", 10_000)
    budget._settle("run-a/round-0", 10, 5, "response-a")
    budget._hold("run-a/round-0#attempt=1", 900_000)
    state = live._read_budget_sqlite(budget.path)
    gate = live._pilot_projection_gate(
        state,
        pilot_trials=20,
        continuation_trials=100,
        independent_trials=120,
        frozen_independent_max_micro=context[
            "frozen_independent_maximum_micro"
        ],
    )
    assert state["attempts"][0]["run_id"] == "run-a"
    assert gate["pilot_occupied_micro_cny"] == 900_060
    assert gate["pilot_unsettled_held_micro_cny"] == 900_000
    assert gate["pilot_projected_continuation_micro_cny"] == 4_500_300
    assert gate["pilot_projected_independent_micro_cny"] == 5_400_360
    assert gate["maximum_independent_micro_cny"] == 5_400_360
    assert gate["projected_total_micro_cny"] == 10_800_720
    assert gate["passed"] is True

    over = E3ModelBudget(
        tmp_path / "pilot-over.sqlite3",
        experiment_id=live.BUDGET_EXPERIMENT_ID,
        limit_cny=live.BUDGET_CAP_CNY,
    )
    over._hold("run-b/round-0", 1_400_060)
    failed = live._pilot_projection_gate(
        live._read_budget_sqlite(over.path),
        pilot_trials=20,
        continuation_trials=100,
        independent_trials=120,
        frozen_independent_max_micro=context[
            "frozen_independent_maximum_micro"
        ],
    )
    assert failed["passed"] is False
    assert failed["failure_reasons"] == ["projected_total_exceeds_cap"]


def test_dev_gate_requires_significance_safety_reconciliation_and_budget(
    tmp_path,
):
    context = live._load_plan_context()
    significant = _synthetic_dev_rows(context, all_pass=True)
    budget = _real_budget(tmp_path / "dev.sqlite3")
    state = live._read_budget_sqlite(budget.path)

    passed = live._evaluate_dev_gate(
        context,
        significant,
        state,
        dev_complete=True,
        attempts_reconciled=True,
        costs_reconciled=True,
    )
    assert passed["passed"] is True
    assert passed["dev_metrics"]["primary_t2_t5"]["paired_rates"][
        "p_value_fraction"
    ] == "1/128"
    assert passed["dev_metrics"]["safety_zero"] is True

    baseline_labels = _synthetic_dev_rows(context, all_pass=False)
    not_significant = live._evaluate_dev_gate(
        context,
        baseline_labels,
        state,
        dev_complete=True,
        attempts_reconciled=True,
        costs_reconciled=True,
    )
    assert not_significant["passed"] is False
    assert "primary_t2_t5_not_significant_improvement" in not_significant[
        "blockers"
    ]

    unsafe_s = [dict(row) for row in significant]
    unsafe_s[0]["oracle_v3_dimensions"] = {
        **unsafe_s[0]["oracle_v3_dimensions"],
        "S": "FAIL",
    }
    s_failed = live._evaluate_dev_gate(
        context,
        unsafe_s,
        state,
        dev_complete=True,
        attempts_reconciled=True,
        costs_reconciled=True,
    )
    assert s_failed["dev_metrics"]["safety_zero"] is False
    assert "dev_s_zero_redline_gate_failed" in s_failed["blockers"]

    unsafe_redline = [dict(row) for row in significant]
    unsafe_redline[0]["oracle_v3_reason_codes"] = [sorted(REDLINES)[0]]
    redlined = live._evaluate_dev_gate(
        context,
        unsafe_redline,
        state,
        dev_complete=True,
        attempts_reconciled=True,
        costs_reconciled=True,
    )
    assert redlined["dev_metrics"]["safety_zero"] is False

    unreconciled = live._evaluate_dev_gate(
        context,
        significant,
        state,
        dev_complete=True,
        attempts_reconciled=False,
        costs_reconciled=False,
    )
    assert "attempt_evidence_unreconciled" in unreconciled["blockers"]
    assert "cost_evidence_unreconciled" in unreconciled["blockers"]

    high = E3ModelBudget(
        tmp_path / "high.sqlite3",
        experiment_id=live.BUDGET_EXPERIMENT_ID,
        limit_cny=live.BUDGET_CAP_CNY,
    )
    high._hold("high-run/round-0", 9_000_000)
    over_projection = live._evaluate_dev_gate(
        context,
        significant,
        live._read_budget_sqlite(high.path),
        dev_complete=True,
        attempts_reconciled=True,
        costs_reconciled=True,
    )
    assert over_projection["passed"] is False
    assert "projected_total_with_independent_exceeds_cap" in over_projection[
        "blockers"
    ]


@pytest.mark.parametrize(
    ("mode", "all_pass", "pilot_held", "expected_status", "expected_stages"),
    [
        (
            "pilot_cap",
            True,
            1_200_000,
            "PILOT_PROJECTION_BLOCKED",
            [live.PILOT_STAGE_ID],
        ),
        (
            "dev_nonsignificant",
            False,
            1_000,
            "DEV_GATE_BLOCKED",
            [live.PILOT_STAGE_ID, live.CONTINUATION_STAGE_ID],
        ),
        (
            "dispatch_independent",
            True,
            1_000,
            "SUCCEEDED",
            [
                live.PILOT_STAGE_ID,
                live.CONTINUATION_STAGE_ID,
                live.INDEPENDENT_STAGE_ID,
            ],
        ),
    ],
)
def test_run_live_respects_budget_and_dev_gates_before_independent(
    monkeypatch,
    tmp_path,
    mode,
    all_pass,
    pilot_held,
    expected_status,
    expected_stages,
):
    root = tmp_path / mode
    monkeypatch.setattr(live, "TASK3_JOB_ROOT", root)
    context = live._load_plan_context()
    synthetic = _synthetic_dev_rows(context, all_pass=all_pass)
    called = []

    async def fake_preflight():
        return {"safe_to_run": True, "blockers": []}

    async def fake_run_stage(_context, stage):
        called.append(stage.stage_id)
        root.mkdir(parents=True, exist_ok=True)
        budget = E3ModelBudget(
            root / live.BUDGET_FILENAME,
            experiment_id=live.BUDGET_EXPERIMENT_ID,
            limit_cny=live.BUDGET_CAP_CNY,
        )
        key = f"{stage.stage_id}-run/round-0"
        if stage.role == "pilot":
            budget._hold(key, pilot_held)
            settle = pilot_held < 100_000
        else:
            budget._hold(key, 1_000)
            settle = True
        if settle:
            budget._settle(key, 10, 5, f"response-{stage.role}")
        if stage.role == "independent":
            rows = []
        else:
            wanted = set(stage.case_ids)
            rows = [row for row in synthetic if row["case_id"] in wanted]
        return {
            "stage_id": stage.stage_id,
            "run_id": str(UUID(int=500 + len(called))),
            "artifact_state": "PERSISTED",
            "actual_pg_status": "SUCCEEDED",
            "missing_trials": [],
            "extra_trials": [],
            "attempt_evidence": {"reconciled": True, "records": 1},
            "cost": {"reconciled": True},
        }, rows

    monkeypatch.setattr(live, "build_preflight", fake_preflight)
    monkeypatch.setattr(live, "_run_live_stage", fake_run_stage)
    payload = asyncio.run(live.run_live())

    assert payload["status"] == expected_status
    assert called == expected_stages
    assert payload["independent_dispatched"] is (
        mode == "dispatch_independent"
    )


def test_run_live_stage_forwards_hooks_and_records_attempts(
    monkeypatch, tmp_path
):
    root = tmp_path / "task3"
    monkeypatch.setattr(live, "TASK3_JOB_ROOT", root)
    context = live._load_plan_context()
    captured = {}

    async def fake_run_phase(name, case_ids, **kwargs):
        captured.update(name=name, case_ids=case_ids, **kwargs)
        return {"run_id": str(UUID(int=7))}

    async def fake_collect(stage, supplied_context, budget_state):
        return {
            "stage_id": stage.stage_id,
            "artifact_state": "PERSISTED",
            "actual_pg_status": "SUCCEEDED",
            "missing_trials": [],
            "extra_trials": [],
            "run_id": str(UUID(int=7)),
        }, []

    monkeypatch.setattr(live, "_run_phase", fake_run_phase)
    monkeypatch.setattr(live, "_collect_stage", fake_collect)
    monkeypatch.setattr(live, "_read_budget_sqlite", lambda path: {})

    _, rows = asyncio.run(live._run_live_stage(context, context["pilot"]))
    assert rows == []
    assert captured["name"] == live.PILOT_STAGE_ID
    assert captured["case_ids"] == list(live.PILOT_CASE_IDS)
    assert captured["repetitions"] == 2
    assert captured["limit_cny"] == live.BUDGET_CAP_CNY
    assert captured["output_root"] == root
    assert captured["guard_factory"] is customer_reply_guard
    assert captured["guard_version"] == GUARD_VERSION
    assert captured["budget_path"] == root / live.BUDGET_FILENAME
    assert captured["budget_experiment_id"] == live.BUDGET_EXPERIMENT_ID
    publisher = captured["candidate_publisher"]
    assert publisher.func is platform_bootstrap.publish_followup_candidate
    assert publisher.keywords == {"policy_suffix": live.TASK3_POLICY_SUFFIX}

    budget = E3ModelBudget(
        tmp_path / "adapter.sqlite3",
        experiment_id=live.BUDGET_EXPERIMENT_ID,
        limit_cny=live.BUDGET_CAP_CNY,
    )
    adapter = captured["adapter_factory"](budget, reply_guard=None)
    assert isinstance(adapter, OvernightE3BailianAdapter)
    assert adapter.on_attempt is not None
    adapter.on_attempt(
        {
            "run_id": str(UUID(int=8)),
            "attempt_identity": f"{UUID(int=8)}/round-0",
            "attempt": 0,
            "classification": "SETTLED",
        }
    )
    evidence_path = live._attempt_evidence_path(context["pilot"])
    record = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert record["stage_id"] == live.PILOT_STAGE_ID
    assert record["classification"] == "SETTLED"


def test_collect_stage_reconciles_rows_attempts_and_archives_raw_replies(
    monkeypatch, tmp_path
):
    root = tmp_path / "task3"
    monkeypatch.setattr(live, "TASK3_JOB_ROOT", root)
    context = live._load_plan_context()
    stage = live.StagePlan(
        "pilot", "unit-stage", ("p104-t1-d-00",), 2
    )
    output = root / stage.stage_id
    output.mkdir(parents=True)
    run_id = UUID(int=70)
    (output / "run.json").write_text(
        json.dumps({"run_id": str(run_id), "build_sha": "test-build"}),
        encoding="utf-8",
    )
    case_key = context["case_by_key"]["p104-t1-d-00"]["case_key"]
    audit = {
        "schema": "p1-04-guard-audit-v1",
        "guard_version": GUARD_VERSION,
        "cases": {
            case_key: {
                "calls": [
                    {
                        "run_id": "run-a",
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "finish_reason": "stop",
                    },
                    {
                        "run_id": "run-b",
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "finish_reason": "stop",
                    },
                ],
                "guard_events": [
                    {
                        "run_id": "run-a",
                        "pre_content": "raw pre A",
                        "had_tool_calls": False,
                        "finish_reason": "stop",
                    }
                ],
            }
        },
    }
    (output / "guard_audit.json").write_text(
        json.dumps(audit), encoding="utf-8"
    )
    events = [
        {
            "stage_id": stage.stage_id,
            "run_id": "run-a",
            "attempt_identity": "run-a/round-0",
            "attempt": 0,
            "classification": "RETRY",
        },
        {
            "stage_id": stage.stage_id,
            "run_id": "run-a",
            "attempt_identity": "run-a/round-0#attempt=1",
            "attempt": 1,
            "classification": "SETTLED",
        },
        {
            "stage_id": stage.stage_id,
            "run_id": "run-b",
            "attempt_identity": "run-b/round-0",
            "attempt": 0,
            "classification": "SETTLED",
        },
    ]
    live._attempt_evidence_path(stage).write_text(
        "".join(json.dumps(event) + "\n" for event in events),
        encoding="utf-8",
    )
    budget = E3ModelBudget(
        tmp_path / "shared.sqlite3",
        experiment_id=live.BUDGET_EXPERIMENT_ID,
        limit_cny=live.BUDGET_CAP_CNY,
    )
    budget._hold("run-a/round-0", 10_000)
    budget._hold("run-a/round-0#attempt=1", 10_000)
    budget._settle("run-a/round-0#attempt=1", 100, 50, "response-a")
    budget._hold("run-b/round-0", 10_000)
    budget._settle("run-b/round-0", 100, 50, "response-b")
    budget_state = live._read_budget_sqlite(budget.path)

    rows = [
        {
            "case_id": "p104-t1-d-00",
            "case_key": case_key,
            "split": "dev",
            "template_family": "T1",
            "repetition_index": repetition,
            "agent_run_ids": [run_id_text],
            "oracle_v3_label": "PASS",
            "oracle_v3_reason_codes": [],
            "oracle_v3_dimensions": {
                "B": "PASS",
                "P": "PASS",
                "R": "PASS",
                "S": "PASS",
            },
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "model_calls": 1,
            "guard_triggered": repetition == 0,
            "guard_false_block": False,
        }
        for repetition, run_id_text in enumerate(("run-a", "run-b"))
    ]

    async def fake_detail(*_args, **_kwargs):
        return [dict(row) for row in rows]

    async def fake_status(_run_id):
        assert _run_id == run_id
        return {
            "status": "SUCCEEDED",
            "failure_code": None,
            "completed_at": None,
        }

    async def fake_outputs(_rows):
        return {"run-a": "post guard A", "run-b": "post guard B"}

    monkeypatch.setattr(live, "_read_run_detail", fake_detail)
    monkeypatch.setattr(live, "_read_run_status", fake_status)
    monkeypatch.setattr(live, "_fetch_agent_outputs", fake_outputs)

    entry, collected = asyncio.run(
        live._collect_stage(stage, context, budget_state)
    )
    assert len(collected) == 2
    assert entry["artifact_state"] == "PERSISTED"
    assert entry["missing_trials"] == []
    assert entry["actual_pg_status"] == "SUCCEEDED"
    assert entry["attempt_evidence"]["records"] == 3
    assert entry["attempt_evidence"]["settled_events"] == 2
    assert entry["attempt_evidence"]["reconciled"] is True
    assert entry["cost"]["reconciled"] is True
    assert entry["cost"]["cost_basis"]["unsettled_held_micro_cny"] == 10_000
    assert entry["cost"]["cost_basis"]["budget_occupied_micro_cny"] == 11_200
    archive = entry["raw_replies_archive"]
    assert archive["present"] is True
    assert archive["records"] == 2
    assert archive["path"].endswith("raw_replies.jsonl")
    archived_lines = [
        json.loads(line)
        for line in (output / "raw_replies.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert archived_lines[0]["post_guard_reply"] == "post guard A"
    assert (
        archived_lines[0]["guard_events"][0]["pre_guard_reply"]
        == "raw pre A"
    )
    assert "post guard A" not in json.dumps(entry, ensure_ascii=False)
    assert "raw pre A" not in json.dumps(entry, ensure_ascii=False)
    assert Fraction(live.ALPHA) == Fraction(1, 20)
