"""Offline five-arm, same-input judge report plus a separate unassisted ablation.

The caller seals predictions before opening references. No model or dataset
is loaded here. Omitted observations are errors, not implicit abstentions.
"""

from __future__ import annotations

from collections import Counter

from packages.core.canonical.json_hash import canonical_json_hash
from scripts import paired_judge_audit as paired

BLIND_FIELDS = {"id", "expected", "observation", "policy", "evidence"}
ARMS = ("rule", "model", "hybrid", "polarity", "candidate")


def _index(records: list[dict]) -> dict[str, dict]:
    result = {}
    if not isinstance(records, list) or not records:
        raise ValueError("Expected nonempty records")
    for row in records:
        if not isinstance(row, dict) or not paired._identifier(row.get("id")):
            raise ValueError("Expected identified records")
        if row["id"] in result:
            raise ValueError("Duplicate record")
        result[row["id"]] = row
    return result


def build_plan(rows: list[dict], references: list[dict]) -> list[dict]:
    """Join independent references only at scoring time. Preserve every source cluster."""
    blind = _index(rows)
    labels = _index(references)
    if blind.keys() != labels.keys():
        raise ValueError("Reference coverage mismatch")
    plan = []
    for key, row in blind.items():
        if row.keys() != BLIND_FIELDS:
            raise ValueError("Unexpected fields in blind input")
        plan.append(
            dict(
                id=key,
                gold=labels[key].get("label"),
                cluster=labels[key].get("cluster"),
                input_hash=canonical_json_hash(row),
            )
        )
    return list(paired._check_plan(plan).values())


def _rate(count: int, total: int) -> float | None:
    return count / total if total else None


def _diagnostics(stats, slots, votes):
    if stats["source"] == "unavailable":
        return {
            "source": "unavailable",
            "n": stats["n"],
            "statuses": stats["statuses"],
            "calls": 0,
            "accuracy": None,
            "correct": None,
        }
    matrix = stats["confusion"]
    p, f, u = (sum(matrix[label].values()) for label in paired.LABELS)
    failed = matrix["FAIL"]
    stats.update(
        eligible_for_rejection=p,
        eligible_for_false_allow=f + u,
        eligible_for_failure_miss=f,
        wrong_abstentions=matrix["PASS"]["UNKNOWN"] + failed["UNKNOWN"],
        false_allow_rate=_rate(stats["false_allow"], f + u),
        false_reject_rate=_rate(stats["false_reject"], p),
        failures_missed=f - failed["FAIL"],
        failure_miss_rate=_rate(f - failed["FAIL"], f),
        fail_to_pass=failed["PASS"],
        fail_to_unknown=failed["UNKNOWN"],
        fail_without_result=failed["NO_RESULT"],
        unknown_to_pass=matrix["UNKNOWN"]["PASS"],
        unknown_to_fail=matrix["UNKNOWN"]["FAIL"],
        unknown_recall=_rate(stats["correct_unknown"], u),
        no_result=stats["n"] - stats["statuses"]["FINAL"],
    )
    if votes is not None:
        stats["secondary_vote_correct"] = sum(
            slot["verdict"] == votes[k]["label"] for k, slot in slots.items()
        )
    return stats


def _route_breakdown(cases, before, after, *, called):
    changes = Counter()
    result = dict(n=0, changed=0, wins=0, losses=0, invalidated=0, corrected_failures=0)
    for k, case in cases.items():
        if bool(after[k]["calls"]) != called:
            continue
        result["n"] += 1
        a, b, gold = before[k]["verdict"], after[k]["verdict"], case["gold"]
        if a == b:
            continue
        result["changed"] += 1
        result["wins"] += b == gold
        result["losses"] += a == gold
        result["invalidated"] += b is None
        result["corrected_failures"] += b == gold == "FAIL"
        changes[f"{a or 'NO_RESULT'}->{b or 'NO_RESULT'}|{gold}"] += 1
    return dict(result, transitions=dict(sorted(changes.items())))


def _previous_comparison(cases, previous, candidate):
    pair = paired._contrast(cases, previous, candidate)
    if pair["comparison"] == "unavailable":
        return pair
    changes = Counter()
    regressions = Counter()
    for k, row in cases.items():
        old, new = previous[k]["verdict"], candidate[k]["verdict"]
        if old != new:
            label = f"{old or 'NO_RESULT'}->{new or 'NO_RESULT'}|{row['gold']}"
            changes[label] += 1
            if old == row["gold"]:
                regressions[label] += 1
    return dict(
        pair,
        transitions=dict(sorted(changes.items())),
        regressions=dict(sorted(regressions.items())),
    )


def contrast(
    plan: list[dict],
    observations: list[dict],
    no_model: list[dict],
    *,
    expected_plan_hash: str,
    votes: list[dict] | None = None,
) -> dict:
    """Score sealed observations with a fixed denominator; no reference substitutions.

    no_model uses the candidate observation schema, source=rule, calls=0.
    All model-dependent arms share one source. A deterministic candidate
    must exactly match its no-model measurement.
    Paired intervals are unadjusted. Route strata are descriptive only.
    """
    if not expected_plan_hash:
        raise ValueError("An independent plan pin is required")
    if type(observations) is not list or any(type(s) is not dict for s in observations):
        raise ValueError("Expected five-arm observation array")
    cases = paired._check_plan(plan)
    previous = _index([s for s in observations if s.get("arm") == "polarity"])
    if previous.keys() != cases.keys():
        raise ValueError("Missing conditioned-polarity slots")
    for slot in previous.values():
        paired._check_slot(slot, cases, ("polarity",))
        if slot["source"] == "rule" or slot["calls"] > 1:
            raise ValueError("Invalid conditioned-polarity provenance or call count")
    if len({slot["source"] for slot in previous.values()}) != 1:
        raise ValueError("Inconsistent conditioned-polarity provenance")
    core = [s for s in observations if s.get("arm") != "polarity"]
    report = paired.audit(plan, core, expected_plan_hash=expected_plan_hash)
    report["arms"]["polarity"] = paired._summary(cases, previous)
    by_arm = {arm: {} for arm in ARMS}
    for slot in observations:
        by_arm[slot["arm"]][slot["id"]] = slot
    report["observation_hash"] = canonical_json_hash([by_arm[a][k] for a in ARMS for k in cases])
    sources = {report["arms"][a]["source"] for a in ("model", "hybrid", "polarity")}
    if len(sources) != 1:
        raise ValueError("Use a single model provenance or explicit unavailable arms")
    source = sources.pop()
    candidate_source = report["arms"]["candidate"]["source"]
    if candidate_source not in (source, "rule"):
        raise ValueError("Candidate must use the same model provenance or be deterministic")
    ablation = _index(no_model)
    if ablation.keys() != cases.keys():
        raise ValueError("Ablation coverage mismatch")
    for slot in no_model:
        paired._check_slot(slot, cases, ("candidate",))
        if slot["source"] != "rule":
            raise ValueError("Ablation must use no model")
    if candidate_source == "rule" and ablation != by_arm["candidate"]:
        raise ValueError("Deterministic candidate differs from the declared ablation")
    secondary = None
    if votes is not None:
        secondary = _index(votes)
        if secondary.keys() != cases.keys() or any(
            vote.get("label") not in paired.LABELS for vote in votes
        ):
            raise ValueError("Invalid secondary votes")
        report["reference_disagreements"] = sum(
            cases[k]["gold"] != vote["label"] for k, vote in secondary.items()
        )
    report["arms"] = {
        arm: _diagnostics(report["arms"][arm], slots, secondary) for arm, slots in by_arm.items()
    }
    report["model_source"] = source
    report["no_model_hash"] = canonical_json_hash([ablation[k] for k in cases])
    report["no_model"] = _diagnostics(paired._summary(cases, ablation), ablation, secondary)
    report["pairs"]["rule_to_no_model"] = paired._contrast(cases, by_arm["rule"], ablation)
    final = by_arm["candidate"]
    for arm in ("rule", "model", "hybrid"):
        report["pairs"][f"{arm}_to_polarity"] = paired._contrast(cases, by_arm[arm], previous)
    report["pairs"]["polarity_to_candidate"] = _previous_comparison(cases, previous, final)
    report["pairs"]["no_model_to_candidate"] = paired._contrast(cases, ablation, final)
    report["routing"] = None
    if candidate_source not in ("unavailable", "rule"):
        report["routing"] = {
            name: _route_breakdown(cases, ablation, final, called=called)
            for name, called in (("called", True), ("not_called", False))
        }
    return report
