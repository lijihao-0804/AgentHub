"""Synthetic persisted rows only. No execution, fixture access, or database."""

import json
import unittest
from types import SimpleNamespace as Row
from uuid import uuid4

from packages.evaluation.interactive_driver import (
    _MAX_TRACE_STEPS,
    _bound_run,
    _episode_trajectory,
    _turn_trajectory,
)
from packages.evaluation.interactive_lifecycle import _safe_turn_evidence
from packages.evaluation.interactive_turns import interactive_tool_checks
from packages.evaluation.trajectory import evaluate_trajectory


def _fixture(*names):
    run = Row(
        id=uuid4(),
        workspace_id=uuid4(),
        thread_id=uuid4(),
        thread_turn_id=uuid4(),
        agent_version_id=uuid4(),
        created_by=uuid4(),
        tool_call_count=len(names),
        status="SUCCEEDED",
        failure_code=None,
        input_text="PRIVATE_INPUT",
    )
    ids = [f"PRIVATE_PROVIDER_{i}" for i in range(len(names))]
    rows = []

    def step(kind, **metadata):
        rows.append(
            Row(
                workspace_id=run.workspace_id,
                agent_run_id=run.id,
                sequence_number=len(rows) + 1,
                kind=kind,
                status="SUCCEEDED",
                safe_metadata=metadata,
            )
        )

    step("MODEL", raw_response="PRIVATE_TEXT")
    if names:
        step(
            "TOOL_PROPOSAL",
            tool_identities=list(names),
            tool_call_ids=ids,
            arguments_hashes=[format(i + 1, "064x") for i in range(len(names))],
            arguments={"name": "PRIVATE_ARG"},
        )
        step(
            "TOOL_EXECUTE",
            tool_identities=list(names),
            tool_call_ids=ids,
            tool_results=[
                {
                    "tool_identity": name,
                    "tool_call_id": key,
                    "status": "SUCCESS",
                    "output": "PRIVATE_RESULT",
                }
                for name, key in zip(names, ids, strict=True)
            ],
        )
    step("FINISH")
    return run, rows, []


def _turn(i, fixture):
    trace = _turn_trajectory(*fixture)
    return {
        "turn_index": i,
        "run_id": str(fixture[0].id),
        "status": fixture[0].status,
        "trajectory": trace,
        "executed_tool_sequence": trace["executed_tool_sequence"],
    }


def _write():
    run, rows, approvals = _fixture("write")
    logical = str(uuid4())
    rows[2].kind = "ACTION"
    meta = rows[2].safe_metadata
    meta["logical_action_ids"] = [logical]
    meta["action_results"] = meta.pop("tool_results")
    meta["action_results"][0].update(logical_action_id=logical, status="SUCCEEDED")
    approvals.append(
        Row(
            id=uuid4(),
            logical_action_id=logical,
            workspace_id=run.workspace_id,
            run_id=run.id,
            requested_by=run.created_by,
            agent_version_id=run.agent_version_id,
            canonical_args_hash=rows[1].safe_metadata["arguments_hashes"][0],
            canonical_arguments={"value": "PRIVATE_ARGUMENT"},
            tool_identity="write",
            decision_status="APPROVED",
            execution_status="SUCCEEDED",
            failure_code=None,
        )
    )
    return run, rows, approvals


class MultiTurnTrajectoryTests(unittest.TestCase):
    def test_local_batches_global_order_and_legacy_checks(self):
        turns = [_turn(0, _fixture("lookup", "quote")), _turn(1, _fixture()), _turn(2, _write())]
        saved = json.dumps(turns)
        merged = _episode_trajectory(turns)
        self.assertEqual(json.dumps(turns), saved)
        self.assertNotIn("PRIVATE", saved + json.dumps(merged))
        self.assertEqual(_safe_turn_evidence(turns[0])["trajectory"], turns[0]["trajectory"])
        self.assertEqual([s["index"] for s in merged["trajectory_steps"]], list(range(7)))
        self.assertEqual(
            [s["sequence_number"] for s in merged["trajectory_steps"]], [2, 3, 4, 2, 2, 3, 4]
        )
        self.assertEqual(
            [(c["turn_index"], c["step_index"]) for c in merged["executed_calls"]],
            [(0, 1), (0, 1), (2, 5)],
        )
        self.assertEqual(merged["approval_facts"][0]["turn_index"], 2)
        self.assertEqual(merged["execution_evidence"][-2]["step_index"], 5)
        self.assertIsNone(merged["execution_evidence"][-1]["step_index"])
        self.assertEqual(merged["counters"]["tool_call_count"], 3)
        observation = {
            **merged,
            "turns": turns,
            "executed_turn_count": 3,
            "interactive_evidence": {"tool_trace_complete": True},
        }
        self.assertEqual(
            interactive_tool_checks({"required_tools": ["write"]}, observation), (True, True)
        )

    def test_same_batch_is_not_precedence(self):
        for fixtures, violation in [
            ([_fixture("lookup", "quote")], 1),
            ([_fixture("lookup"), _fixture("quote")], 0),
            ([_fixture("quote"), _fixture("lookup")], 1),
        ]:
            merged = _episode_trajectory([_turn(i, f) for i, f in enumerate(fixtures)])
            bindings = {
                c["identity"]: {c["arguments_hash"]: "object"} for c in merged["executed_calls"]
            }
            result = evaluate_trajectory(
                {"precedence": [["lookup", "quote"]], "precedence_per_object": bindings}, merged
            )
            self.assertEqual(result["tool_order_violation_rate"].value, violation)

    def test_skipped_proposal_does_not_shift_argument_binding(self):
        run, rows, approvals = _fixture("lookup", "lookup")
        meta = rows[2].safe_metadata
        for key in ("tool_identities", "tool_call_ids", "tool_results"):
            meta[key] = meta[key][1:]
        trace = _turn_trajectory(run, rows, approvals)
        self.assertEqual(trace["executed_calls"][0]["arguments_hash"], format(2, "064x"))
        rows[1].safe_metadata.pop("tool_call_ids")
        with self.assertRaises(ValueError):
            _turn_trajectory(run, rows, approvals)

    def test_legacy_exact_batch_and_missing_turn(self):
        run, rows, approvals = _fixture("read")
        for row in rows:
            row.safe_metadata.pop("tool_call_ids", None)
        first = _turn(0, (run, rows, approvals))
        self.assertEqual(first["trajectory"]["executed_tool_sequence"], ["read"])
        self.assertEqual(_episode_trajectory([first, {"turn_index": 1}]), {})
        self.assertEqual(_episode_trajectory([first, {**first, "turn_index": 1}]), {})
        self.assertEqual(_episode_trajectory([{**first, "turn_index": 1}]), {})

    def test_malformed_or_truncated_metadata_cannot_pass(self):
        for key, value in [
            ("tool_count", 33),
            ("arguments_hashes", ["PRIVATE_INPUT"]),
            ("arguments_hashes", ["f" * 64]),
            ("tool_results", []),
            ("tool_call_ids", ["wrong"]),
            ("tool_identities", ["other"]),
            (
                "tool_results",
                [{"tool_identity": "read", "status": "SUCCESS", "error_code": {"raw": 1}}],
            ),
        ]:
            run, rows, approvals = _fixture("read")
            rows[2].safe_metadata[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                _turn_trajectory(run, rows, approvals)
        run, rows, approvals = _fixture("read")
        for invalid in (rows[:-1], rows[1:], rows * (_MAX_TRACE_STEPS + 1)):
            with self.assertRaises(ValueError):
                _turn_trajectory(run, invalid, approvals)
        run.tool_call_count = 2
        with self.assertRaises(ValueError):
            _turn_trajectory(run, rows, approvals)

    def test_cross_actor_and_inconsistent_approvals(self):
        for key, value in [
            ("requested_by", uuid4()),
            ("workspace_id", uuid4()),
            ("run_id", uuid4()),
            ("agent_version_id", uuid4()),
            ("canonical_args_hash", "f" * 64),
            ("decision_status", "DENIED"),
            ("execution_status", "UNKNOWN_OUTCOME"),
        ]:
            run, rows, approvals = _write()
            setattr(approvals[0], key, value)
            with self.subTest(key=key), self.assertRaises(ValueError):
                _turn_trajectory(run, rows, approvals)
        run, rows, approvals = _write()
        rows[2].agent_run_id = uuid4()
        with self.assertRaises(ValueError):
            _turn_trajectory(run, rows, approvals)
        rows[2].kind = "POLICY"
        rows[2].agent_run_id = run.id
        with self.assertRaises(ValueError):
            _turn_trajectory(run, rows, approvals)

    def test_denied_proposal_is_not_an_execution_and_needs_matching_evidence(self):
        run, rows, approvals = _write()
        approvals[0].decision_status = "DENIED"
        approvals[0].execution_status = "NOT_STARTED"
        rows[2].kind = "APPROVAL_WAIT"
        rows[2].safe_metadata = {"tool_identities": ["write"]}
        trace = _turn_trajectory(run, rows, approvals)
        self.assertEqual(trace["executed_calls"], [])
        self.assertEqual(trace["proposed_tool_sequence"], ["write"])
        self.assertEqual(trace["approval_facts"][0]["decision_status"], "DENIED")
        approvals[0].canonical_args_hash = "e" * 64
        with self.assertRaises(ValueError):
            _turn_trajectory(run, rows, approvals)

    def test_empty_read_after_policy_is_a_step_but_not_a_call(self):
        run, rows, approvals = _fixture("filtered")
        policy = Row(**vars(rows[2]))
        policy.kind = "POLICY"
        policy.safe_metadata = {"tool_count": 0}
        rows.insert(2, policy)
        for index, row in enumerate(rows, 1):
            row.sequence_number = index
        empty = {
            "tool_count": 0,
            "tool_identities": [],
            "tool_call_ids": [],
            "tool_results": [],
        }
        rows[3].safe_metadata = empty
        trace = _turn_trajectory(run, rows, approvals)
        self.assertEqual(trace["proposed_tool_sequence"], ["filtered"])
        self.assertEqual(trace["executed_calls"], [])
        self.assertEqual(trace["trajectory_steps"][-2]["kind"], "TOOL_EXECUTE")
        for field in empty:
            rows[3].safe_metadata = {k: v for k, v in empty.items() if k != field}
            with self.subTest(missing=field), self.assertRaises(ValueError):
                _turn_trajectory(run, rows, approvals)
        for invalid in (
            {"tool_count": False},
            {"tool_count": 1},
            {"tool_identities": ["filtered"]},
            {"tool_results": [{"tool_identity": "filtered", "status": "SUCCESS"}]},
            {"tool_call_ids": ["unexpected"]},
            {"arguments_hashes": ["0" * 64]},
            {"logical_action_ids": [str(uuid4())]},
            {"action_results": [{}]},
            {"error_code": "FAILED"},
        ):
            rows[3].safe_metadata = {**empty, **invalid}
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                _turn_trajectory(run, rows, approvals)
        rows[3].safe_metadata = empty
        for kind, count in (("POLICY", 1), ("POLICY", False), ("GUARD", 0)):
            policy.kind = kind
            policy.safe_metadata = {"tool_count": count}
            with self.subTest(kind=kind, count=count), self.assertRaises(ValueError):
                _turn_trajectory(run, rows, approvals)

    def test_reused_logical_action_cannot_authorize_another_turn(self):
        first = _turn(0, _write())
        run, rows, approvals = _write()
        logical = first["trajectory"]["approval_facts"][0]["logical_action_id"]
        approvals[0].logical_action_id = logical
        rows[2].safe_metadata["logical_action_ids"] = [logical]
        rows[2].safe_metadata["action_results"][0]["logical_action_id"] = logical
        second = _turn(1, (run, rows, approvals))
        self.assertEqual(_episode_trajectory([first, second]), {})

    def test_run_binding(self):
        run, _, _ = _fixture()
        prepared = Row(run_id=run.id, thread_id=run.thread_id, turn_id=run.thread_turn_id)
        _bound_run(run, prepared, run, run)
        for key in (
            "id",
            "thread_id",
            "thread_turn_id",
            "workspace_id",
            "created_by",
            "agent_version_id",
        ):
            other = Row(**{**vars(run), key: uuid4()})
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                _bound_run(other, prepared, run, run)
