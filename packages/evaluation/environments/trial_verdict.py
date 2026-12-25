"""Keep the independent check alongside the native result, including on recovery.

The digest detects mismatched stored artifacts. It is not an authentication
mechanism. Replay against the frozen input is required for an independent audit.
"""

from collections.abc import Mapping

from packages.core.canonical.json_hash import canonical_json_hash

VERSION = "transaction-audit-v1"


def _receipt(expected, observation, report):
    return canonical_json_hash(
        {
            "assertions": expected["assertions"],
            "report": report,
            "instance": observation["instance_id"],
            "case": observation["interactive_case_id"],
            "version": observation["resolved_spec_hash"],
            "runs": observation["turns"],
            "count": observation.get("executed_turn_count"),
            "business": observation.get("business_outcome"),
            "semantic": observation.get("interactive_evidence"),
            "assertion": observation["environment"]["assertion"],
            "trace": observation["transaction_trace"],
        }
    )


def review_transaction(data, expected, observation):
    """Execute before committing the terminal observation. Never invoke a model."""
    from packages.evaluation.environments.trial_audit import audit_episode

    original = observation["environment"]["assertion"]
    facts = {**original["observed"], "transaction_trace": observation["transaction_trace"]}
    result = audit_episode(data, expected["assertions"], facts)
    if facts.get("input_hash") != canonical_json_hash(data):
        result = {"status": "UNKNOWN", "reasons": ["INPUT_BINDING_MISMATCH"], "turns": []}
    state = result["status"]
    if state not in ("PASS", "FAIL", "UNKNOWN"):
        raise ValueError("UNEXPECTED_BUSINESS_AUDIT_STATUS")
    report = {
        "version": VERSION,
        "input_hash": canonical_json_hash(data),
        "status": state,
        "disagreement": state != "UNKNOWN" and original["passed"] != (state == "PASS"),
        "reasons": result["reasons"],
        "turns": result["turns"],
    }
    return {**report, "receipt": _receipt(expected, observation, report)}


def transaction_status(expected: Mapping, observation: Mapping) -> str:
    """Both evaluators must agree on a complete, matching observation."""
    try:
        report = dict(observation["transaction_audit"])
        receipt = report.pop("receipt")
        trace = observation["transaction_trace"]
        runs = [turn["run_id"] for turn in observation["turns"]]
        native = observation["environment"]["assertion"]
        if (
            report["version"] != VERSION
            or report["status"] not in ("PASS", "FAIL")
            or report["disagreement"] is not False
            or report["input_hash"] != native["observed"]["input_hash"]
            or observation.get("executed_turn_count") != 5
            or observation["environment"].get("kind") != "business_fixture"
            or observation["environment"].get("version") != "transaction-v1"
            or observation.get("business_outcome") != native
            or native["passed"] is not (report["status"] == "PASS")
            or type(trace) is not list
            or len(trace) != 5
            or len(runs) != 5
            or not all(isinstance(run, str) and run for run in runs)
            or len(set(runs)) != 5
            or canonical_json_hash(trace) != native["observed"]["trace_hash"]
            or receipt != _receipt(expected, observation, report)
        ):
            return "UNKNOWN"
        return report["status"]
    except (KeyError, TypeError, ValueError, AttributeError):
        return "UNKNOWN"
