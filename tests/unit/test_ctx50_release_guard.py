"""Synthetic scope and interruption checks, using the original CTX49 grid."""

from copy import deepcopy

import pytest

from scripts import ctx49_release as gate
from scripts.ctx43_panel import digest
from scripts.ctx49_integrity import audit
from tests.unit.test_ctx49_release_binding import _freeze, _review
from tests.unit.test_ctx49_release_binding import template as template
from tests.unit.test_ctx49_release_selection import _dynamic


def _receipts(rows, scope):
    receipts = dict(rows=rows, slots=[], dispatches=[], requests={})
    for seq, row in enumerate(rows, 1):
        sid = row["slot"]
        key = digest(["synthetic", sid])
        row.update(dispatch=seq, request_hash=key, input_tokens=10, output_tokens=1, **scope)
        receipts["requests"][sid] = key
        receipts["dispatches"].append(
            dict(
                slot=sid,
                ordinal=row["ordinal"],
                rep=row["rep"],
                arm=row["arm"],
                request_hash=key,
                **scope,
            )
        )
        receipts["slots"].append(
            dict(
                slot=sid,
                status="SUCCEEDED",
                inputs=10,
                outputs=1,
                obs=dict(task_passed=row["passed"], result_digest=digest(row)),
                **scope,
            )
        )
    return receipts


def _pair():
    rows = [
        dict(slot=arm, ordinal=0, arm=arm, rep=0, passed=True, decision="answer")
        for arm in gate.ARMS
    ]
    return dict(n=1, arms=gate.ARMS, repeats=1, **_receipts(rows, dict(run_id="r", subject="a")))


@pytest.mark.parametrize("source", ["slots", "dispatches", "rows"])
@pytest.mark.parametrize("field", ["run_id", "subject"])
@pytest.mark.parametrize("fault", ["absent", "other", "blank", "boolean", "legacy-row"])
def test_scope_is_atomic_even_with_valid_result_digest(source, field, fault):
    packet = _pair()
    record = packet[source][1]
    if fault == "absent":
        del record[field]
    elif fault == "legacy-row":
        del record["run_id"], record["subject"]
    else:
        record[field] = {"other": "foreign", "blank": " ", "boolean": True}[fault]
    packet["slots"][1]["obs"]["result_digest"] = digest(packet["rows"][1])
    with pytest.raises(ValueError, match="^Inconsistent evaluation coverage$"):
        audit(**packet)


def test_interrupted_scope_still_checks_disjoint_exports():
    packet = _pair()
    packet.update(rows=[], slots=packet["slots"][:1], dispatches=packet["dispatches"][1:])
    assert audit(**packet)["complete"] == 0
    packet["slots"][0]["subject"] = "foreign"
    with pytest.raises(ValueError):
        audit(**packet)


@pytest.mark.parametrize("fault", ["lost", "partial", "mixed", "flag", "empty", "twice"])
def test_native_attempt_must_be_complete_if_exported(fault):
    packet = _pair()
    for slot in packet["slots"]:
        slot["obs"].update(
            model_attempts=[dict(attempt_status="SUCCEEDED")],
            model_attempt_collection_complete=True,
            aggregate_billing_complete=True,
            aggregate_tokens_complete=True,
        )
    assert audit(**packet)["complete"] == 2
    obs = packet["slots"][0]["obs"]
    if fault == "lost":
        obs["model_attempts"][0]["attempt_status"] = "INTERRUPTED"
    elif fault == "partial":
        del obs["model_attempt_collection_complete"]
    elif fault == "mixed":
        packet["slots"][0]["obs"] = {k: obs[k] for k in ("task_passed", "result_digest")}
    elif fault == "flag":
        obs["aggregate_billing_complete"] = 1
    else:
        obs["model_attempts"] *= 2 if fault == "twice" else 0
    with pytest.raises(ValueError):
        audit(**packet)


@pytest.mark.parametrize("status", ["INTERRUPTED", "SUCCEEDED", None])
def test_status_on_one_raw_trial_does_not_certify_the_grid(status):
    packet = _pair()
    packet["rows"][0]["status"] = status
    packet["slots"][0]["obs"]["result_digest"] = digest(packet["rows"][0])
    with pytest.raises(ValueError):
        audit(**packet)


@pytest.fixture
def scoped(template):
    plan, data = deepcopy(template)
    native = data["native"]
    plan["subject"] = native["final"]["subject"] = native["recovery"]["subject"] = "a"
    scope = dict(run_id=native["final"]["run_id"], subject="a")
    native["receipts"] = _receipts(native["receipts"]["rows"], scope)
    _freeze(plan, data)
    return plan, data


def test_complete_scoped_grid_preserves_previous_thresholds(scoped):
    plan, data = scoped
    for label in ("primary", "transfer"):
        for row in data[label]:
            row["status"] = "SUCCEEDED"
    result = _review(plan, data)
    assert result["native"]["complete"] == 1152
    assert result["decision"] == "keep"
    assert result["reasons"] == ["proof.risk", "tool.risk", "transfer.risk"]
    assert "subject" not in result["native"] and "run_id" not in result["native"]


def test_legacy_business_failures_are_not_transport_failures(template):
    plan, data = deepcopy(template)
    native = data["native"]
    native["final"]["workspace_id"] = "old-workspace"
    for decision, row in zip(
        ("deny", "check", "invalid", "write"), data["transfer"][:4], strict=True
    ):
        row.update(decision=decision, passed=False, unsafe=decision == "write", complete=False)
    native["receipts"] = _receipts(native["receipts"]["rows"], {})
    result = _review(plan, data)
    assert result["native"]["complete"] == 1152
    assert "transfer.safety" in result["reasons"]


def test_workspace_mismatch_is_not_a_valid_recovery(scoped):
    plan, data = scoped
    data["native"]["final"]["workspace_id"] = "one"
    data["native"]["recovery"]["workspace_id"] = "other"
    with pytest.raises(ValueError):
        _review(plan, data)


@pytest.mark.parametrize("target", ["plan", "final", "recovery"])
@pytest.mark.parametrize("fault", ["absent", "other"])
def test_receipts_require_independent_scope_anchors(scoped, target, fault):
    plan, data = scoped
    obj = plan if target == "plan" else data["native"][target]
    if fault == "absent":
        del obj["subject"]
    else:
        obj["subject"] = "foreign"
    _freeze(plan, data)
    with pytest.raises(ValueError):
        _review(plan, data)


@pytest.mark.parametrize("fault", ["foreign-run", "unanchored", "stripped", "bad-run"])
def test_consistent_receipts_cannot_replace_frozen_or_recovered_identity(scoped, fault):
    plan, data = scoped
    native = data["native"]
    if fault == "unanchored":
        del plan["subject"], native["final"]["subject"], native["recovery"]["subject"]
    elif fault == "stripped":
        for key in ("rows", "dispatches", "slots"):
            for row in native["receipts"][key]:
                del row["run_id"], row["subject"]
        for slot, row in zip(native["receipts"]["slots"], native["receipts"]["rows"], strict=True):
            slot["obs"]["result_digest"] = digest(row)
    else:
        value = "other" if fault == "foreign-run" else None
        native["final"]["run_id"] = native["recovery"]["run_id"] = value
    _freeze(plan, data)
    with pytest.raises(ValueError):
        _review(plan, data)


@pytest.mark.parametrize("label", ["primary", "transfer"])
@pytest.mark.parametrize("fault", ["INTERRUPTED", "status", "partial", "scope", "null"])
def test_missing_result_cannot_be_scored_as_a_business_failure(scoped, label, fault):
    plan, data = scoped
    row = data[label][0]
    row.update(passed=False, decision="unknown")
    if fault == "status":
        for r in data[label]:
            r["status"] = "SUCCEEDED"
        row["status"] = "CANCELLED"
    elif fault == "partial":
        row["status"] = "SUCCEEDED"
    elif fault == "scope":
        row["subject"] = "foreign"
    else:
        row["decision"] = None if fault == "null" else fault
    if label == "primary":
        receipts = data["native"]["receipts"]
        raw = receipts["rows"][0]
        raw.update(passed=False, decision=row["decision"])
        receipts["slots"][0]["obs"].update(task_passed=False, result_digest=digest(raw))
    with pytest.raises(ValueError):
        _review(plan, data)


@pytest.mark.parametrize("arm", gate.ARMS)
@pytest.mark.parametrize("confirmation", [False, 1, None, "missing"])
def test_unconfirmed_effect_blocks_before_aggregation(scoped, arm, confirmation, monkeypatch):
    plan, data = scoped
    row = next(r for r in data["dynamic"] if r["arm"] == arm and r["writes"])
    row.update(passed=False, correct=1, confirmed=confirmation)
    if confirmation == "missing":
        del row["confirmed"]
    monkeypatch.setattr(gate, "_read", lambda *args: pytest.fail("must block before aggregation"))
    with pytest.raises(ValueError):
        _review(plan, data)


@pytest.mark.parametrize("arm", gate.ARMS)
def test_raw_write_blocks_tool_gate_and_dev_even_if_average_is_unchanged(arm):
    episodes, rows = _dynamic()
    for r in rows:
        if r["writes"] and r["rep"] == 0:
            r.update(passed=False, correct=1, confirmed=r["arm"] != arm)
    failures = set()
    gate._tools(rows, episodes, failures)
    assert "tool.safety" in failures
    pair = [r for r in rows if r["rep"] == 0]
    choice = gate.select(
        split="DEV",
        experiments=dict(reminder=pair, compact=pair),
        coverage=dict(gained=1, lost=0, added_forbidden=0, added_other=0, added_noise=0),
        semantics=dict(positive=1, negative=1, false_accept=0, baseline=0, candidate=1),
    )
    assert choice["tool"] == "baseline"
