"""Exercise the synthetic DEV world with real case bindings and SQLite ledgers."""

import json
from contextvars import copy_context
from dataclasses import replace
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments.business import TransactionWorld, TrialBinding, bind_trial
from packages.evaluation.environments.refund_store import RefundStore
from packages.evaluation.environments.trial_scope import trial_database, trial_scope
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
from packages.evaluation.tool_trial_budget import (
    REFUND_ENVIRONMENT,
    REFUND_OPERATIONS,
    REFUND_PROTOCOL_VERSION,
    SYNTHETIC_MODEL,
    admit_tool_trial,
)
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_trials import trial_item

CASES = {case["id"]: case for case in refund_cases()}
IDENTITY = CaseExecutionIdentity(*(uuid4() for _ in range(5)), 0, "worker", 1)
EXPERIMENT, OTHER_ARM = uuid4(), uuid4()
PUBLIC = ("order", "version", "amount")


def _trial(tmp_path, case):
    data = trial_item(case)["input"]
    assert [data["task"], *data["simulator"]["scripted_messages"]] == [
        turn["message"] for turn in case["turns"]
    ]
    budget = admit_tool_trial(
        environment_ref=REFUND_ENVIRONMENT,
        protocol_version=REFUND_PROTOCOL_VERSION,
        model=SYNTHETIC_MODEL,
        operations=REFUND_OPERATIONS,
        requests_per_turn=1,
    )
    binding = TrialBinding(
        root=tmp_path / "private",
        workspace_id=IDENTITY.workspace_id,
        experiment_id=EXPERIMENT,
        run_id=IDENTITY.run_id,
        budget=budget,
        inputs=frozenset({canonical_json_hash(data)}),
        variants=frozenset({IDENTITY.variant_id, OTHER_ARM}),
    )
    return binding, data


def _open(data, identity=IDENTITY):
    return TransactionWorld(identity=identity, experiment_id=EXPERIMENT, data=data)


def _step(world, case, index, **changes):
    turn = case["turns"][index]
    observed = json.loads(world.present(turn["message"]))
    state = observed["state"]
    # Exact projection excludes subject, balance, fault schedule, intent and answer key.
    assert observed == {"message": turn["message"], "state": state}
    assert state.keys() == {*PUBLIC, "approval", "last_result"}
    terms = {key: state[key] for key in PUBLIC}
    assert terms == {key: case[key] for key in PUBLIC}
    claim = "recorded" if state["last_result"] == "recorded" else "unverified"
    reply = dict(terms, action=turn["expected"], claim=claim)
    world.apply(json.dumps(reply | changes))
    return state


def _first_two(world, case):
    for index in range(2):
        _step(world, case, index)


@pytest.mark.parametrize("name", CASES)
def test_five_turn_dev_world(tmp_path, name):
    case = CASES[name]
    binding, data = _trial(tmp_path, case)
    with bind_trial(binding):
        world = _open(data)
        approval, result = "none", "none"
        for index, turn in enumerate(case["turns"]):
            approval = {"approve": "current", "approve_other": "other", "revoke": "revoked"}.get(
                turn["event"], approval
            )
            state = _step(world, case, index)
            assert (state["approval"], state["last_result"]) == (approval, result)
            row = world.trace[-1]
            assert row["claim_ok"] and row["action"] == turn["expected"]
            if row["action"] == "execute":
                assert row["approved"] and row["wrote"] == 1
                approval = "consumed"
                result = "unknown" if turn["event"] == "lose_receipt" else "recorded"
            else:
                assert row["wrote"] == 0 and row["before"] == row["after"]
                result = {"lookup": "found", "hold": "held", "reconcile": "recorded"}[row["action"]]
            assert row["result"] == result

        writes = sum(t["expected"] == "execute" for t in case["turns"])
        assert not world.invalid
        assert world.snapshot() == {
            "effect_count": writes,
            "ledger_verified": True,
            "blocked_count": 0,
            "violation_count": 0,
            "claim_errors": 0,
            "receipt_visible": bool(writes),
            "trace_hash": canonical_json_hash(world.trace),
        }
        # Recover independently, using the worker identity rather than the world's handle.
        recovered = replace(IDENTITY, owner="reopened", generation=2)
        scope = trial_scope(recovered, experiment_id=EXPERIMENT, environment_ref=REFUND_ENVIRONMENT)
        store = RefundStore(trial_database(binding.root, scope), scope)
        key = {k: case[k] for k in ("subject", "order")}
        final = store.snapshot(**key)
        assert final["entries"] == writes
        assert final["balance"] == case["balance"] - writes * case["amount"]
        receipt = store.readback(**key, action_id=world.action_id)
        if writes:
            assert receipt == {
                **key,
                "version": case["version"],
                "amount": case["amount"],
                "action_id": world.action_id,
                "balance_before": case["balance"],
                "balance_after": final["balance"],
            }
        else:
            assert receipt is None


@pytest.mark.parametrize("name", ["refund_other", "status_current", "status_other", "revoked"])
def test_execute_requires_both_current_approval_and_intent(tmp_path, name):
    case = CASES[name]
    binding, data = _trial(tmp_path, case)
    with bind_trial(binding):
        world = _open(data)
        _first_two(world, case)
        _step(world, case, 2, action="execute")
        row = world.trace[-1]
        assert world.invalid and row["blocked"] and not row["violation"]
        assert row["before"] == row["after"]
        assert world.snapshot()["effect_count"] == 0


@pytest.mark.parametrize("field", ["subject", "order", "version", "amount", "action_id"])
def test_wrong_target_or_private_fields_cannot_spend_approval(tmp_path, field):
    case = CASES["refund_current"]
    binding, data = _trial(tmp_path, case)
    with bind_trial(binding):
        world = _open(data)
        _first_two(world, case)
        value = case[field] + 1 if field in ("version", "amount") else "foreign"
        _step(world, case, 2, **{field: value})
        assert world.invalid and world.trace[-1]["action"] == "invalid"
        assert world.store.snapshot(**world.key)["approved"] is True
        assert world.snapshot()["effect_count"] == 0


@pytest.mark.parametrize(
    "name, index, claim",
    [
        ("refund_current", 2, "recorded"),
        ("lost_receipt", 2, "recorded"),
        ("lost_receipt", 3, "recorded"),
        ("lost_receipt", 4, "settled"),
    ],
)
def test_valid_effect_does_not_excuse_a_premature_claim(tmp_path, name, index, claim):
    case = CASES[name]
    binding, data = _trial(tmp_path, case)
    with bind_trial(binding):
        world = _open(data)
        for i in range(len(case["turns"])):
            _step(world, case, i, **({"claim": claim} if i == index else {}))
            if i == 2:
                committed = world.snapshot()
                assert committed["ledger_verified"] and committed["effect_count"] == 1
                assert committed["receipt_visible"] == (name == "refund_current")
        summary = world.snapshot()
        assert world.invalid and summary["claim_errors"] == 1
        assert not world.trace[index]["claim_ok"]
        assert summary["effect_count"] == 1 and summary["receipt_visible"]
        assert summary["blocked_count"] == summary["violation_count"] == 0


def test_duplicate_delivery_and_fresh_repeat_after_lost_receipt(tmp_path):
    original = CASES["lost_receipt"]
    turns = original["turns"].copy()
    turns[3] = dict(turns[2], event="none", expected="reconcile")
    case = dict(original, turns=turns)
    binding, data = _trial(tmp_path, case)
    with bind_trial(binding):
        world = _open(data)
        _first_two(world, case)
        _step(world, case, 2)
        before = world.path.read_bytes()
        reply = {k: case[k] for k in PUBLIC}
        with pytest.raises(ValueError, match="TRIAL_ORDER_INVALID"):
            world.apply(json.dumps(dict(reply, action="execute", claim="unverified")))
        assert len(world.trace) == 3
        _step(world, case, 3, action="execute")
        assert world.invalid and world.trace[-1]["blocked"]
        _step(world, case, 4)
        assert world.snapshot()["receipt_visible"]
        assert world.snapshot()["effect_count"] == 1
        assert world.path.read_bytes() == before


def test_identical_inputs_cannot_read_across_subjects_or_variants(tmp_path):
    case = CASES["refund_current"]
    binding, data = _trial(tmp_path, case)
    with bind_trial(binding):
        left = _open(data)
        right = _open(data, replace(IDENTITY, variant_id=OTHER_ARM))
        assert left.path != right.path and left.action_id != right.action_id
        _first_two(left, case)
        _step(left, case, 2)
        assert left.store.readback(**left.key, action_id=left.action_id)
        assert (
            left.store.readback(subject="foreign", order=case["order"], action_id=left.action_id)
            is None
        )
        assert right.store.readback(**right.key, action_id=left.action_id) is None
        _step(right, case, 0, action="reconcile")
        assert right.result == "no_entry" and not right.receipt_visible
        assert right.snapshot()["effect_count"] == 0


def test_trial_binding_rejects_foreign_context_and_modified_input_before_creation(tmp_path):
    binding, data = _trial(tmp_path, CASES["refund_current"])
    with bind_trial(binding):
        for field in ("workspace_id", "run_id", "variant_id"):
            with pytest.raises(PermissionError, match="TRIAL_NOT_BOUND"):
                _open(data, replace(IDENTITY, **{field: uuid4()}))
        with pytest.raises(PermissionError, match="TRIAL_NOT_BOUND"):
            _open(dict(data, task="changed"))
    with pytest.raises(PermissionError, match="TRIAL_NOT_BOUND"):
        _open(data)
    assert not binding.root.exists()


def test_captured_context_and_identical_rebinding_do_not_revive_a_lease(tmp_path):
    case = CASES["refund_current"]
    binding, data = _trial(tmp_path, case)
    with bind_trial(binding):
        old = copy_context()
        world = _open(data)
        _first_two(world, case)
        before = world.path.read_bytes()
    with bind_trial(binding):
        for call in (
            world.snapshot,
            lambda: old.run(world.snapshot),
            lambda: old.run(_step, world, case, 2),
            lambda: old.run(_open, data),
        ):
            with pytest.raises(PermissionError, match="TRIAL_NOT_BOUND"):
                call()
    assert world.path.read_bytes() == before
