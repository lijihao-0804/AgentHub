"""Offline audit of one frozen three-label plan. Run with python -m scripts.paired_judge_audit.

Each case requires one explicit slot per arm, even for missing receipts. UNKNOWN
is a valid final prediction. UNKNOWN_OUTCOME is a dispatch with no confirmed
result. Neither absent artifacts nor invalid outputs earn agreement credit.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from dataclasses import asdict
from itertools import combinations
from pathlib import Path

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.statistics.paired_contrast import PairedValue, paired_contrast

HISTORICAL = ("rule", "model", "hybrid")
ARMS = (*HISTORICAL, "candidate")
LABELS = ("PASS", "FAIL", "UNKNOWN")
STATUSES = ("FINAL", "MISSING", "INVALID", "UNKNOWN_OUTCOME")
SOURCES = ("rule", "real", "simulated", "unavailable")
_PLAN = {"id", "cluster", "input_hash", "gold"}
_SLOT = {"id", "input_hash", "arm", "status", "verdict", "source", "calls", "cost_micros"}


def _identifier(value):
    return type(value) is str and bool(value) and value == value.strip() and value.isprintable()


def _check_plan(plan):
    if type(plan) is not list or not plan:
        raise ValueError("Expected a nonempty plan array")
    cases = {}
    hashes = set()
    for row in plan:
        if type(row) is not dict or row.keys() != _PLAN:
            raise ValueError("Invalid plan fields")
        if not _identifier(row["id"]) or not _identifier(row["cluster"]):
            raise ValueError("Invalid case or cluster")
        digest = row["input_hash"]
        if type(digest) is not str or not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("Invalid input hash")
        if row["gold"] not in LABELS:
            raise ValueError("Invalid reference label")
        if row["id"] in cases or digest in hashes:
            raise ValueError("Duplicate plan id or input hash")
        cases[row["id"]] = row
        hashes.add(digest)
    return dict(sorted(cases.items()))


def _check_slot(slot, cases, arms):
    if type(slot) is not dict or slot.keys() != _SLOT:
        raise ValueError("Invalid observation fields")
    case, arm, status = slot["id"], slot["arm"], slot["status"]
    if not _identifier(case) or case not in cases or arm not in arms:
        raise ValueError("Unplanned case or arm")
    if slot["input_hash"] != cases[case]["input_hash"]:
        raise ValueError("Mismatched input hash")
    if status not in STATUSES:
        raise ValueError("Invalid status")
    if status == "FINAL":
        if slot["verdict"] not in LABELS:
            raise ValueError("Final verdict must be PASS, FAIL or UNKNOWN")
    elif slot["verdict"] is not None:
        raise ValueError("Unconfirmed verdict must be null")

    source, calls, cost = slot["source"], slot["calls"], slot["cost_micros"]
    if source not in SOURCES or (arm == "rule" and source != "rule"):
        raise ValueError("Invalid arm source")
    if arm in ("model", "hybrid") and source == "rule":
        raise ValueError("Cannot substitute a rule for a model-based baseline")
    if type(calls) is not int or calls < 0:
        raise ValueError("Invalid call count")
    if cost is not None and (type(cost) is not int or cost < 0):
        raise ValueError("Invalid metering")
    if not calls and cost != 0:
        raise ValueError("No-call slot must cost zero")
    if source == "rule" and calls:
        raise ValueError("Rule slot cannot use a model")
    if source == "simulated" and cost != 0:
        raise ValueError("Simulated calls cannot incur provider cost")
    if source == "unavailable" and status != "MISSING":
        raise ValueError("Unavailable arm must report missing slots")
    if status == "MISSING" and calls:
        raise ValueError("Use UNKNOWN_OUTCOME for dispatched, unconfirmed calls")
    if status == "UNKNOWN_OUTCOME" and not calls:
        raise ValueError("Unknown outcome requires a dispatch")
    if arm == "model" and status != "MISSING" and not calls:
        raise ValueError("Pure model requires an invocation")
    return case, arm


def _summary(cases, slots):
    n = len(cases)
    source = next(iter(slots.values()))["source"]
    matrix = {label: dict.fromkeys((*LABELS, "NO_RESULT"), 0) for label in LABELS}
    statuses = dict.fromkeys(STATUSES, 0)
    for key, slot in slots.items():
        statuses[slot["status"]] += 1
        matrix[cases[key]["gold"]][slot["verdict"] or "NO_RESULT"] += 1
    correct = sum(matrix[label][label] for label in LABELS)
    passed = matrix["PASS"]
    abstained = sum(row["UNKNOWN"] for row in matrix.values())
    calls = sum(slot["calls"] for slot in slots.values())
    unknown = sum(slot["cost_micros"] is None for slot in slots.values())
    known = sum(s["cost_micros"] for s in slots.values() if s["cost_micros"] is not None)
    decisive = statuses["FINAL"] - abstained
    return {
        "source": source,
        "n": n,
        "correct": correct,
        "accuracy": correct / n,
        "confusion": matrix,
        "statuses": statuses,
        "final_coverage": statuses["FINAL"] / n,
        "decisive": decisive,
        "decisive_coverage": decisive / n,
        "predicted_unknown": abstained,
        "correct_unknown": matrix["UNKNOWN"]["UNKNOWN"],
        "false_allow": matrix["FAIL"]["PASS"] + matrix["UNKNOWN"]["PASS"],
        "false_reject": passed["FAIL"],
        "pass_to_unknown": passed["UNKNOWN"],
        "pass_without_result": passed["NO_RESULT"],
        "pass_not_granted": sum(passed.values()) - passed["PASS"],
        "calls": calls,
        "real_calls": calls if source == "real" else 0,
        "simulated_calls": calls if source == "simulated" else 0,
        "called_slots": sum(s["calls"] > 0 for s in slots.values()),
        "unknown_cost_slots": unknown,
        "known_cost_micros": known,
        "cost_micros": None if unknown else known,
    }


def _contrast(cases, before, after):
    sources = {next(iter(rows.values()))["source"] for rows in (before, after)}
    if "unavailable" in sources:
        # No estimate of model quality exists for an entirely unrun comparator.
        return {"comparison": "unavailable", "n": len(cases), "accuracy_contrast": None}
    pairs = []
    newly_allowed = blocked = 0
    changed = called_wins = called_losses = 0
    for key, row in cases.items():
        gold = row["gold"]
        a, b = before[key]["verdict"], after[key]["verdict"]
        pairs.append(PairedValue(key, row["cluster"], int(a == gold), int(b == gold)))
        changed += a != b
        if after[key]["calls"]:
            called_wins += a != gold and b == gold
            called_losses += a == gold and b != gold
        if gold != "PASS":
            newly_allowed += a != "PASS" and b == "PASS"
            blocked += a == "PASS" and b != "PASS"
    wins = sum(p.after > p.before for p in pairs)
    losses = sum(p.after < p.before for p in pairs)
    return {
        "comparison": "simulation_involved" if "simulated" in sources else "observed",
        "n": len(cases),
        "wins": wins,
        "losses": losses,
        "ties": len(pairs) - wins - losses,
        "changed_verdicts": changed,
        "wins_on_called_slots": called_wins,
        "losses_on_called_slots": called_losses,
        "new_false_allows": newly_allowed,
        "removed_false_allows": blocked,
        "accuracy_contrast": asdict(paired_contrast(pairs)),
    }


def audit(plan, observations, *, arms=ARMS, expected_plan_hash=None):
    """Validate the entire Cartesian plan before computing any paired statistic.

    Historical mode is explicit. For a blind run, pin expected_plan_hash before
    opening predictions. The hash covers the plan ordered by id, including gold.
    Sources are arm-level provenance. Simulated and real calls are never pooled.
    """
    if type(arms) not in (tuple, list) or tuple(arms) not in (ARMS, HISTORICAL):
        raise ValueError("Expected four ordered arms or explicit historical baselines")
    cases = _check_plan(plan)
    digest = canonical_json_hash(list(cases.values()))
    if expected_plan_hash is not None and digest != expected_plan_hash:
        raise ValueError("Plan does not match its frozen hash")
    if type(observations) is not list:
        raise ValueError("Expected observation array")
    slots = {arm: {} for arm in arms}
    for slot in observations:
        key, arm = _check_slot(slot, cases, arms)
        if key in slots[arm]:
            raise ValueError("Duplicate slot")
        slots[arm][key] = slot
    for arm, rows in slots.items():
        if rows.keys() != cases.keys():
            raise ValueError(f"Incomplete {arm} plan: supply explicit missing slots")
        if len({slot["source"] for slot in rows.values()}) != 1:
            raise ValueError(f"Inconsistent sources within {arm}")
    return {
        "plan_hash": digest,
        "observation_hash": canonical_json_hash([slots[a][k] for a in arms for k in cases]),
        "n": len(cases),
        "clusters": len({p["cluster"] for p in cases.values()}),
        "gold": dict(Counter(row["gold"] for row in cases.values())),
        "arms": {arm: _summary(cases, rows) for arm, rows in slots.items()},
        "pairs": {
            f"{a}_to_{b}": _contrast(cases, slots[a], slots[b]) for a, b in combinations(arms, 2)
        },
    }


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return obj


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("observations", type=Path)
    parser.add_argument("--historical", action="store_true")
    parser.add_argument("--expected-plan-hash")
    args = parser.parse_args()
    result = audit(
        _read(args.plan),
        _read(args.observations),
        arms=HISTORICAL if args.historical else ARMS,
        expected_plan_hash=args.expected_plan_hash,
    )
    print(json.dumps(result, allow_nan=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
