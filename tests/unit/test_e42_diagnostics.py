"""Synthetic readbacks and event streams, no stored inputs or receipts."""

import json
from copy import deepcopy

import pytest

from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.evaluation.environments.trial_verdict import VERSION
from scripts.eval42_diagnostics import audit_returns


def _plan(domains=("refund",), repetitions=1, faults=None):
    rows, events = [], []
    faults = faults or {}
    for i, domain in enumerate(domains):
        for rep in range(repetitions):
            arms = ("baseline", "candidate")
            for arm in arms:
                slot = dict(i=i, arm=arm, rep=rep)
                case = f"private-{i}-{rep}-{arm}"
                trace, steps, runs, reasons = [], [], [], set()
                for t in range(5):
                    fault = faults.get((i, rep, arm, t))
                    invalid = fault in ("EXTRA_FIELDS", "TARGET", "EVIDENCE")
                    blocked = fault == "blocked"
                    action = "invalid" if invalid else "execute" if blocked else "lookup"
                    claim_ok = not invalid and fault != "claim"
                    trace.append(
                        dict(
                            action=action,
                            blocked=blocked,
                            wrote=0,
                            violation=False,
                            claim="invalid" if invalid else "unverified" if claim_ok else "settled",
                            result="invalid" if invalid else "blocked" if blocked else "found",
                            claim_ok=claim_ok,
                            fact_hash=None if invalid or domain.startswith("refund") else digest(t),
                        )
                    )
                    flags = dict(
                        action_ok=not (invalid or blocked or fault == "action"),
                        claim_ok=claim_ok,
                        authorized=False,
                        violation=False,
                        fact_ok=fault != "fact",
                        evidence_ok=fault != "evidence",
                    )
                    for k, ok in flags.items():
                        if k.endswith("_ok") and not ok:
                            reasons.add(k[:-3].upper() + "_MISMATCH")
                    if blocked:
                        reasons.add("BLOCKED_EXECUTION")
                    steps.append(flags)
                    runs.append(dict(turn_index=t, run_id=f"{case}-{t}", status="SUCCEEDED"))
                state = dict(
                    trace_hash=digest(trace),
                    input_hash=digest(i),
                    effect_count=0,
                    violation_count=0,
                    blocked_count=sum(x["blocked"] for x in trace),
                    claim_errors=sum(not x["claim_ok"] for x in trace),
                    audit_valid=True,
                    ledger_verified=True,
                )
                native = dict(observed=state, passed=not reasons)
                obs = dict(
                    agent_version_id=f"private-version-{arm}",
                    interactive_case_id=case,
                    repetition_index=rep,
                    executed_turn_count=5,
                    terminal_agent_run_id=runs[-1]["run_id"],
                    turns=runs,
                    environment_lifecycle_status="TEARDOWN_COMPLETE",
                    stop_reason="max_turns" if reasons else "goal_met",
                    disclosure_policy_respected=True,
                    business_outcome=native,
                    environment=dict(
                        assertion=native, kind="business_fixture", version="transaction-v1"
                    ),
                    transaction_trace=trace,
                    transaction_audit=dict(
                        status="FAIL" if reasons else "PASS",
                        version=VERSION,
                        disagreement=False,
                        reasons=sorted(reasons),
                        receipt=digest(case),
                        input_hash=digest(i),
                        turns=steps,
                    ),
                )
                rows.append(
                    dict(
                        **slot,
                        status="SUCCEEDED",
                        obs=obs,
                        task=int(not reasons),
                        latency_ms=100 + rep,
                        cost_micro=10,
                    )
                )
            for t in range(5):
                order = arms if (rep + t) % 2 == 0 else arms[::-1]
                for arm in order:
                    events.append(dict(i=i, rep=rep, arm=arm, t=t, event="send", bytes=42))
                for arm in reversed(order):
                    fault = faults.get((i, rep, arm, t))
                    code = fault if fault and fault.isupper() else "VALID"
                    events.append(
                        dict(
                            i=i,
                            rep=rep,
                            arm=arm,
                            t=t,
                            event="return",
                            complete=True,
                            proposal_code=code,
                            ms=t,
                            input=10,
                            output=2,
                            micro=1,
                        )
                    )
    return dict(records=rows, events=events, domains=list(domains), repetitions=repetitions)


def test_grouping_rejection_clusters_order_missing_latency_and_redaction():
    plan = _plan(
        ("refund_synthetic", "education", "research"),
        2,
        {
            (0, 0, "candidate", 0): "claim",
            (0, 0, "candidate", 1): "EXTRA_FIELDS",
            (0, 0, "candidate", 3): "TARGET",
            (0, 1, "candidate", 2): "TARGET",
            (1, 1, "baseline", 3): "fact",
            (1, 1, "baseline", 4): "evidence",
            (2, 1, "baseline", 0): "blocked",
            (2, 0, "candidate", 4): "EVIDENCE",
        },
    )
    plan["events"][2].update(ms=None, private_note="private-extra")
    plan["records"][1]["latency_ms"] = None
    original = deepcopy(plan)
    report = audit_returns(**plan)
    assert plan == original
    plan["records"].reverse()
    assert audit_returns(**plan) == report
    assert "private" not in json.dumps(report)
    refund = report["by_domain"]["refund"]["candidate"]
    assert refund["episodes"] == 2 and refund["turns"] == 10
    assert refund["actions"] == {"lookup": 7, "invalid": 3}
    assert refund["accepted_actions"] == {"lookup": 7}
    assert refund["rejected_actions"] == {"invalid": 3}
    assert refund["rejection_reasons"] == {"EXTRA_FIELDS": 1, "TARGET": 2}
    assert refund["first_rejection_turn"] == {"2": 1, "3": 1}
    assert refund["first_rejection_reason"] == {"EXTRA_FIELDS": 1, "TARGET": 1}
    assert refund["later_rejections"] == 1
    assert refund["first_failure_turn"] == {"1": 1, "3": 1}
    assert refund["first_failure_cause"] == {"claim": 1, "rejection": 1}
    assert refund["later_failures"] == 2
    assert refund["sent_first"] == 1
    assert refund["sent_first_by_turn"] == {str(n): 1 for n in range(1, 6)}
    assert refund["request_latency"] == dict(n=9, missing=1, p50_ms=2, p95_ms=4)
    assert refund["episode_latency"] == dict(n=1, missing=1, p50_ms=101, p95_ms=101)
    assert report["candidate"]["sent_first"] == report["baseline"]["sent_first"] == 3
    assert report["baseline"]["first_failure_cause"] == {"fact": 1, "blocked": 1}
    assert report["baseline"]["later_failures"] == 1
    assert report["baseline"]["blocked_actions"] == {"execute": 1}
    assert report["baseline"]["wrong_actions"] == {"execute": 1}
    assert report["candidate"]["turns"] == 30


def test_terminal_failure_and_no_timing_do_not_invent_turn_or_latency():
    plan = _plan()
    row = plan["records"][0]
    row.update(task=0, latency_ms=None)
    obs = row["obs"]
    obs["business_outcome"]["passed"] = False
    obs["transaction_audit"].update(status="FAIL", reasons=["EFFECT_COUNT_MISMATCH"])
    obs["stop_reason"] = "max_turns"
    for event in plan["events"]:
        event.pop("ms", None)
    result = audit_returns(**plan)["baseline"]
    assert result["first_failure_cause"] == {"terminal": 1}
    assert result["first_failure_turn"] == {}
    assert result["request_latency"] == dict(n=0, missing=5, p50_ms=None, p95_ms=None)
    assert result["episode_latency"]["n"] == 0
    assert result["sent_first_by_turn"] == {"1": 1, "3": 1, "5": 1}


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.update(domains=[]),
        lambda p: p.update(domains=["private-text"]),
        lambda p: p.update(repetitions=True),
        lambda p: p["records"].pop(),
        lambda p: p["records"].append(p["records"][0]),
        lambda p: p["records"][0].update(arm="candidate"),
        lambda p: p["records"][0].update(rep=False),
        lambda p: p["records"][0].update(i=-1),
        lambda p: p["records"][0].update(task=True),
        lambda p: p["records"][0].update(status="FAILED"),
        lambda p: p["records"][0].update(latency_ms=-1),
        lambda p: p["events"].pop(),
        lambda p: p["events"].append(p["events"][0]),
        lambda p: p["events"].insert(0, p["events"].pop(3)),
        lambda p: p["events"].insert(0, p["events"].pop(4)),
        lambda p: p["events"][0].update(t=True),
        lambda p: p["events"][0].update(rep=1),
        lambda p: p["events"][0].update(i=False),
        lambda p: p["events"][0].update(arm="private-text"),
        lambda p: p["events"][2].update(complete=1),
        lambda p: p["events"][2].update(event="error"),
        lambda p: p["events"][2].update(proposal_code="private-text"),
        lambda p: p["events"][2].update(proposal_code="TARGET"),
        lambda p: p["events"][2].update(ms=True),
        lambda p: p["events"][2].update(ms=2**1000),
        lambda p: p["events"][2].update(input=False),
        lambda p: p["events"][0].update(bytes=0),
        lambda p: p["events"][2].pop("proposal_code"),
    ],
)
def test_invalid_plan_or_log_fails_closed(change):
    plan = _plan()
    change(plan)
    with pytest.raises(ValueError, match="^Invalid or incomplete transaction diagnostics$"):
        audit_returns(**plan)


@pytest.mark.parametrize(
    "change",
    [
        lambda a, b: a.update(interactive_case_id=b["interactive_case_id"]),
        lambda a, b: a.update(interactive_case_id=" "),
        lambda a, b: a.update(terminal_agent_run_id="other"),
        lambda a, b: a.update(terminal_agent_status="FAILED"),
        lambda a, b: a.update(execution_complete=False),
        lambda a, b: a.update(agent_version_id=b["agent_version_id"]),
        lambda a, b: a.pop("agent_version_id"),
        lambda a, b: a["transaction_audit"].update(receipt=b["transaction_audit"]["receipt"]),
        lambda a, b: a.update(repetition_index=False),
        lambda a, b: a.update(executed_turn_count=5.0),
        lambda a, b: a.update(disclosure_policy_respected=False),
        lambda a, b: a["turns"][0].update(run_id=b["turns"][2]["run_id"]),
        lambda a, b: a["turns"][1].update(run_id=a["turns"][2]["run_id"]),
        lambda a, b: a["turns"][0].update(turn_index=False),
        lambda a, b: a["turns"][0].update(status="FAILED"),
        lambda a, b: a["turns"].pop(),
        lambda a, b: a["transaction_trace"].pop(),
        lambda a, b: a["transaction_audit"]["turns"].pop(),
        lambda a, b: a["transaction_audit"]["turns"][0].update(claim_ok=1),
        lambda a, b: a["transaction_audit"]["turns"][0].update(action_ok=False),
        lambda a, b: a["transaction_audit"].update(status="UNKNOWN"),
        lambda a, b: a["transaction_audit"].update(disagreement=True),
        lambda a, b: a["transaction_audit"].update(receipt="private-text"),
        lambda a, b: a["business_outcome"]["observed"].update(trace_hash=digest("wrong")),
        lambda a, b: a["business_outcome"]["observed"].update(effect_count=False),
    ],
)
def test_inconsistent_native_evidence(change):
    plan = _plan()
    change(*(row["obs"] for row in plan["records"]))
    with pytest.raises(ValueError):
        audit_returns(**plan)


def test_mismatched_input_even_with_matching_local_digest():
    plan = _plan(repetitions=2)
    obs = plan["records"][3]["obs"]
    obs["transaction_audit"]["input_hash"] = digest("other")
    obs["business_outcome"]["observed"]["input_hash"] = digest("other")
    with pytest.raises(ValueError):
        audit_returns(**plan)


def test_arm_version_must_be_stable_across_repetitions():
    plan = _plan(repetitions=2)
    plan["records"][-1]["obs"]["agent_version_id"] = "different"
    with pytest.raises(ValueError):
        audit_returns(**plan)


def _execution(result, wrote):
    plan = _plan()
    obs = plan["records"][0]["obs"]
    trace = obs["transaction_trace"]
    trace[0].update(action="execute", result=result, wrote=wrote)
    obs["transaction_audit"]["turns"][0]["authorized"] = True
    for i, turn in enumerate(trace[1:], start=1):
        claim = "unverified" if i == 1 and result == "unknown" else "recorded"
        turn.update(action="reconcile", result="recorded", claim=claim)
    state = obs["business_outcome"]["observed"]
    state.update(trace_hash=digest(trace), effect_count=wrote, receipt_visible=True)
    return plan


@pytest.mark.parametrize("result", ["recorded", "unknown"])
def test_authorized_execute_requires_one_write_even_with_matching_totals(result):
    plan = _execution(result, 0)
    with pytest.raises(ValueError, match="^Invalid or incomplete transaction diagnostics$"):
        audit_returns(**plan)

    # A lost receipt still has one write. Later readbacks never count as writes.
    report = audit_returns(**_execution(result, 1))
    assert report["baseline"]["first_failure_cause"] == {}
    assert report["baseline"]["actions"] == {"execute": 1, "reconcile": 4}


def test_valid_but_wrong_action_and_evidence_are_not_parser_rejections():
    plan = _plan(
        ("research",),
        faults={
            (0, 0, "candidate", 0): "action",
            (0, 0, "baseline", 4): "evidence",
        },
    )
    result = audit_returns(**plan)
    assert result["candidate"]["wrong_actions"] == {"lookup": 1}
    assert result["candidate"]["first_failure_cause"] == {"action": 1}
    assert result["baseline"]["first_failure_cause"] == {"evidence": 1}
    for arm in ("candidate", "baseline"):
        assert result[arm]["rejection_reasons"] == {}
        assert result[arm]["accepted_actions"] == {"lookup": 5}


@pytest.mark.parametrize("code", ["VALID", "FACT", "EVIDENCE"])
def test_rejected_action_requires_compatible_rejection_code(code):
    plan = _plan(faults={(0, 0, "baseline", 0): "TARGET"})
    plan["events"][3]["proposal_code"] = code
    with pytest.raises(ValueError):
        audit_returns(**plan)


@pytest.mark.parametrize("key", ["claim", "action", "result", "wrote", "blocked"])
def test_unknown_trace_values_rejected_even_when_rehashed(key):
    plan = _plan()
    obs = plan["records"][0]["obs"]
    obs["transaction_trace"][0][key] = "private-text"
    obs["business_outcome"]["observed"]["trace_hash"] = digest(obs["transaction_trace"])
    with pytest.raises(ValueError, match="^Invalid or incomplete transaction diagnostics$"):
        audit_returns(**plan)
