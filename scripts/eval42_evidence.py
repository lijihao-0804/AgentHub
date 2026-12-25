"""Offline transaction-v1 diagnostics. No file access, per-case output or scoring changes.

The caller supplies the complete reviewed plan and compare readback. Their external
release identity, arm labels and parent status cannot be authenticated from these
two inputs. No decision about publication is produced.
"""

import re
from collections import Counter

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets import validate_dataset_items
from packages.evaluation.environments.business import (
    TRIAL_DOMAINS,
    answer_choices,
    evidence_choices,
    fact_hash,
    validate_task,
)
from packages.evaluation.environments.trial_verdict import review_transaction, transaction_status
from scripts.eval41_compare import compare

_DOMAINS = {ref: name for name, ref in TRIAL_DOMAINS.items()}
_KINDS = ("exact", "missing", "redundant", "wrong", "mixed", "ambiguous", "invalid")
_EMPTY = {fact_hash("无提问"): "no_question", fact_hash("缺证"): "insufficient"}
_HASH = re.compile("[0-9a-f]{64}")


def _relation(mask, target):
    if mask == target:
        return "exact"
    common = mask & target
    if common == mask:
        return "missing"
    if common == target:
        return "redundant"
    return "mixed" if common else "wrong"


def _nearest(mask, choices):
    """Minimize source insertions + deletions. Ties need a unanimous diagnosis."""
    distances = {target: (mask ^ target).bit_count() for target in choices}
    best = min(distances.values())
    nearest = [target for target, distance in distances.items() if distance == best]
    kinds = {_relation(mask, target) for target in nearest}
    return (kinds.pop() if len(kinds) == 1 else "ambiguous"), len(nearest) > 1


def _require(ok):
    if not ok:
        raise ValueError("Inconsistent evidence readback")


def _targets(row):
    events = row["input"]["simulator"]["world"]["events"]
    gold = row["expected"]["assertions"]
    options = evidence_choices(events, gold["evidence"])
    answers = answer_choices(gold["answers"])
    for event, choices, hashes in zip(events, options, answers, strict=True):
        reserved = hashes.intersection(_EMPTY)
        if reserved:
            _require(choices == {0} and len(hashes) == 1)
            question = _EMPTY[next(iter(reserved))]
        else:
            _require(0 not in choices)
            question = "supported"
        yield len(event["sources"]), choices, question


def _checked_records(rows, records, domains, repetitions):
    # Reuse the complete slot, run identity, measurements and native projection checks.
    report = compare(records, domains=domains, repetitions=repetitions, parent_succeeded=False)
    _require(report["complete"])
    specs, versions, indexed = {}, {}, {}
    instances = set()
    for record in records:
        i, arm, rep = record["i"], record["arm"], record["rep"]
        obs = record["obs"]
        data, expected = rows[i]["input"], rows[i]["expected"]
        _require(obs["repetition_index"] == rep)
        instance = obs["instance_id"]
        _require(type(instance) is str and instance and instance not in instances)
        instances.add(instance)
        spec = obs["resolved_spec_hash"]
        _require(_HASH.fullmatch(spec) and specs.setdefault(arm, spec) == spec)
        version = obs.get("agent_version_id")
        _require(version is None or (type(version) is str and version))
        _require(versions.setdefault(arm, version) == version)
        audit = review_transaction(data, expected, obs)
        _require(transaction_status(expected, obs) == audit["status"] != "UNKNOWN")
        _require(obs["transaction_audit"] == audit and len(audit["turns"]) == 5)
        for event in obs["transaction_trace"]:
            if event["action"] == "invalid":
                _require(
                    event["claim"] == "invalid"
                    and event["fact_hash"] is None
                    and event["source_mask"] == 0
                )
            else:
                _require(event["claim"] in ("unverified", "recorded", "settled"))
            if domains[i] == "refund":
                _require(event["source_mask"] == 0 and event["fact_hash"] is None)
        indexed[i, arm, rep] = obs
    _require(len(set(specs.values())) == 2)
    _require(
        set(versions.values()) == {None}
        or (None not in versions.values() and len(set(versions.values())) == 2)
    )
    return indexed


def _counts():
    return Counter(dict.fromkeys(_KINDS, 0))


def _arm():
    return {
        "turns": 0,
        "diagnosis": _counts(),
        "by_question": {q: _counts() for q in ("supported", "no_question", "insufficient")},
        "by_fact": {f: _counts() for f in ("correct", "incorrect", "invalid")},
        "nearest_ties": 0,
        "audit_evidence_ok": 0,
        "audit_fact_and_evidence_ok": 0,
    }


def _record(summary, obs, index, target):
    width, choices, question = target
    event = obs["transaction_trace"][index]
    flags = obs["transaction_audit"]["turns"][index]
    mask, fact = event["source_mask"], event["fact_hash"]
    _require(type(mask) is int and 0 <= mask < 1 << width)
    _require(flags["evidence_ok"] is (mask in choices))
    invalid = event["action"] == "invalid"
    if invalid:
        kind, tied, quality = "invalid", False, "invalid"
    else:
        _require(_HASH.fullmatch(fact))
        kind, tied = _nearest(mask, choices)
        quality = "correct" if flags["fact_ok"] else "incorrect"
    summary["turns"] += 1
    summary["diagnosis"][kind] += 1
    summary["by_fact"][quality][kind] += 1
    summary["by_question"][question][kind] += 1
    summary["nearest_ties"] += tied
    summary["audit_evidence_ok"] += flags["evidence_ok"]
    summary["audit_fact_and_evidence_ok"] += flags["evidence_ok"] and flags["fact_ok"]
    return fact, mask, kind


def _summarize(rows, records):
    _require(type(rows) is list and rows and validate_dataset_items(rows) == rows)
    split = rows[0]["split"]
    repetitions = {"DEV": 1, "HOLDOUT": 3}[split]
    for i, row in enumerate(rows):
        _require(row["ordinal"] == i and row["split"] == split and row["category"] == "INTERACTIVE")
        validate_task(row["input"])
    domains = [_DOMAINS[row["input"]["environment_ref"]] for row in rows]
    indexed = _checked_records(rows, records, domains, repetitions)
    result = {}
    for i, domain in enumerate(domains):
        if domain == "refund":
            continue
        if domain not in result:
            result[domain] = {
                "baseline": _arm(),
                "candidate": _arm(),
                "paired": Counter(
                    turns=0,
                    same_fact=0,
                    different_sources_same_fact=0,
                    both_exact_different_sources_same_fact=0,
                ),
            }
        group = result[domain]
        paired = group["paired"]
        for turn, target in enumerate(_targets(rows[i])):
            for rep in range(repetitions):
                left, right = (
                    _record(group[arm], indexed[i, arm, rep], turn, target)
                    for arm in ("baseline", "candidate")
                )
                paired["turns"] += 1
                if left[0] is not None and left[0] == right[0]:
                    paired["same_fact"] += 1
                    if left[1] != right[1]:
                        paired["different_sources_same_fact"] += 1
                        paired["both_exact_different_sources_same_fact"] += (
                            left[2] == right[2] == "exact"
                        )
    return {"repetitions": repetitions, "by_domain": result}


def summarize_evidence(rows, records) -> dict:
    """Aggregate paired arms by cited domain. Refund slots are verified and excluded.

    Same fact means identical non-null normalized hashes at the same plan slot
    and turn. An invalid proposal always gets its own bin, even when the native
    zero mask matches an empty target. No missing slot is silently dropped.
    """
    try:
        return _summarize(rows, records)
    except (
        AgentHubError,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
    ):
        raise ValueError("Invalid or incomplete evidence plan or readback") from None
