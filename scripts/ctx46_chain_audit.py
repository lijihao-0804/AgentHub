"""Post-hoc CTX46 main-panel counts. Never used for projection or generation."""

from scripts.ctx43_cases import validate_cases
from scripts.ctx46_metrics import STRATEGIES, _events

from scripts import ctx45_breakdown

_LENGTHS = ("1", "2", "3+")
_DECISIONS = ("answer", "unknown", "other")


def _counts():
    return dict.fromkeys(
        (
            "questions",
            "all3",
            "rows",
            "passed",
            "invalid",
            "missing",
            "extra",
            "over_refusal",
            "action_ok",
            "evidence_ok",
            "correct_refs_wrong_value",
            "correct_action_and_refs_wrong_value",
        ),
        0,
    )


def _tally(cell, attempts):
    cell["questions"] += 1
    cell["all3"] += all(r["passed"] for r in attempts)
    for row in attempts:
        p = row["proposal_audit"]
        cell["rows"] += 1
        cell["passed"] += row["passed"]
        if not p["valid"]:
            cell["invalid"] += 1
            continue
        cell["missing"] += p["missing_refs"] > 0
        cell["extra"] += p["extra_refs"] > 0
        for flag in ("over_refusal", "action_ok", "evidence_ok"):
            cell[flag] += p[flag]
        wrong_value = p["evidence_ok"] and not p["value_ok"]
        cell["correct_refs_wrong_value"] += wrong_value
        cell["correct_action_and_refs_wrong_value"] += p["action_ok"] and wrong_value


def _pairs():
    return dict.fromkeys(("families", "both_all3", "a_only_all3", "b_only_all3", "neither_all3"), 0)


def _index(cases, rows):
    if type(cases) is not list or len(cases) != 220 or type(rows) is not list or len(rows) != 1320:
        raise ValueError("Expected the complete CTX46 main panel")
    validate_cases(cases)
    # Checks the full ordinal x repetition x arm grid, domain balance and audit flags.
    ctx45_breakdown.summarize(rows)
    slots = {}
    for row in rows:
        q, arm = row["ordinal"], row["arm"]
        case = cases[q]
        if (
            any(row.get(k) != case[k] for k in ("domain", "family", "side"))
            or row["expected_action"] != case["gold"]["action"]
            or row.get("protocol", "ctx46-1") != "ctx46-1"
            or row.get("strategy") != STRATEGIES[arm]
        ):
            raise ValueError("Attempt does not match case or protocol")
        p = row["proposal_audit"]
        if p["valid"] and not {"missing_refs", "extra_refs"} <= p.keys():
            raise ValueError("Missing citation diagnostics")
        _events(row)  # Same evidence consistency checks as the main metrics.
        slots[q, arm, row["rep"]] = row
    return slots


def summarize(cases: list[dict], rows: list[dict]) -> dict:
    """Count attempts by expected decision and pairs by ordered (a, b) lengths.

    Missing and extra count overlapping valid proposals against the nearest
    alternative from the audit. Length uses the shortest annotated alternative.
    A family passes only if all six final outcomes pass in the same arm.
    """
    slots = _index(cases, rows)
    lengths = []
    families = {}
    for q, case in enumerate(cases):
        shortest = min(map(len, case["gold"]["groups"]))
        lengths.append(_LENGTHS[min(shortest, 3) - 1])
        families.setdefault(case["family"], {})[case["side"]] = q

    arms = {}
    for arm in STRATEGIES:
        overall = _counts()
        by_length = {
            length: {key: _counts() for key in ("all", *_DECISIONS)} for length in _LENGTHS
        }
        all3 = []
        for q, case in enumerate(cases):
            attempts = [slots[q, arm, rep] for rep in range(3)]
            all3.append(all(r["passed"] for r in attempts))
            action = case["gold"]["action"]
            bucket = by_length[lengths[q]]
            decision = action if action in _DECISIONS else "other"
            for cell in (overall, bucket["all"], bucket[decision]):
                _tally(cell, attempts)

        pairs = _pairs()
        matrix = {a: {b: _pairs() for b in _LENGTHS} for a in _LENGTHS}
        for sides in families.values():
            a, b = sides["a"], sides["b"]
            outcome = ("neither_all3", "a_only_all3", "b_only_all3", "both_all3")[
                int(all3[a]) + 2 * int(all3[b])
            ]
            for cell in (pairs, matrix[lengths[a]][lengths[b]]):
                cell["families"] += 1
                cell[outcome] += 1
        arms[arm] = {
            "overall": overall,
            "by_length": by_length,
            "counterfactual": {"overall": pairs, "by_a_then_b_length": matrix},
        }
    return {
        "schema": "ctx46.chain_audit.v1",
        "protocol": "ctx46-1",
        "length_note": "最短充分引用组的记录数只是代理指标，不能推断实际推理跳数或难度。",
        "arms": arms,
    }
