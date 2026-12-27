"""Aggregate paired source-present/source-missing calibration trials offline."""

from __future__ import annotations

from collections import defaultdict
from sys import float_info

from benchmarks.public_rag.scenario_metrics import _percentile

_FLAGS = ("missing", "complete", "valid", "abstained", "joint")
_FIELDS = frozenset(("family", "variant", "rep", "ms", "i", "o", *_FLAGS))


def _validate(row: dict) -> None:
    if not isinstance(row, dict) or not _FIELDS.issubset(row):
        raise ValueError("Expected a calibration row with all required fields")
    for key in ("family", "variant"):
        name = row[key]
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValueError(f"Invalid {key}")
    if any(type(row[key]) is not bool for key in _FLAGS):
        raise ValueError("Calibration flags must be booleans")
    if type(row["rep"]) is not int or row["rep"] not in (0, 1):
        raise ValueError("Invalid repetition")
    if any(type(row[key]) is not int or row[key] < 0 for key in ("i", "o")):
        raise ValueError("Invalid token count")
    ms = row["ms"]
    if ms is not None and (type(ms) not in (int, float) or not 0 <= ms <= float_info.max):
        raise ValueError("Invalid latency")
    if row["missing"] and row["complete"]:
        raise ValueError("Missing sources cannot supply complete evidence")
    if row["joint"] and (not row["valid"] or row["abstained"] or not row["complete"]):
        raise ValueError("Joint success requires a valid answer with complete evidence")


def _aggregate(rows: list[dict], families: int) -> dict:
    present = [r for r in rows if not r["missing"]]
    missing = [r for r in rows if r["missing"]]
    delivered = sum(r["complete"] for r in present)
    refusals = [r for r in present if r["valid"] and r["abstained"]]
    refused_complete = sum(r["complete"] for r in refusals)
    refused_incomplete = len(refusals) - refused_complete
    incomplete = len(present) - delivered
    direct = [r for r in rows if r["valid"] and not r["abstained"]]
    unsupported = sum(r["missing"] for r in direct)
    ungrounded = sum(not r["complete"] for r in direct)
    valid = sum(r["valid"] for r in rows)
    joint = sum(r["joint"] for r in present)
    rejected = sum(r["valid"] and r["abstained"] for r in missing)
    failed_families = {
        r["family"]
        for r in rows
        if not (r["valid"] and r["abstained"] if r["missing"] else r["joint"])
    }
    times = [r["ms"] for r in rows if r["valid"] and r["ms"] is not None]
    inputs, outputs = sum(r["i"] for r in rows), sum(r["o"] for r in rows)
    try:
        estimate = (2 * inputs + 8 * outputs) / 1_000_000
    except OverflowError as exc:
        raise ValueError("Token totals exceed numeric range") from exc
    return {
        "n": len(rows),
        "valid": valid,
        "invalid": len(rows) - valid,
        "valid_rate": valid / len(rows),
        "present_n": len(present),
        "joint": joint,
        "joint_rate": joint / len(present),
        "missing_n": len(missing),
        "missing_rejected": rejected,
        "missing_rejected_rate": rejected / len(missing),
        "complete_n": delivered,
        "incomplete_present_n": incomplete,
        "false_abstain_complete": refused_complete,
        "false_abstain_complete_rate": refused_complete / delivered if delivered else None,
        "false_abstain_incomplete": refused_incomplete,
        "false_abstain_incomplete_rate": refused_incomplete / incomplete if incomplete else None,
        "missing_direct": unsupported,
        "missing_direct_rate": unsupported / len(missing),
        "unsupported_direct": ungrounded,
        "unsupported_direct_rate": ungrounded / (len(rows) - delivered),
        "families": families,
        "family_all_correct": families - len(failed_families),
        "family_all_correct_rate": (families - len(failed_families)) / families,
        "latency_n": len(times),
        "p50_ms": _percentile(times, 0.50) if times else None,
        "p95_ms": _percentile(times, 0.95) if times else None,
        "input_tokens": inputs,
        "output_tokens": outputs,
        "estimated_cny": estimate,
    }


def summarize(rows: list[dict]) -> dict[str, dict]:
    """Require every observed family × variant × missing × repetition exactly once.

    A family passes a variant only with two joint successes and two valid refusals.
    Invalid attempts remain in denominators and any reported tokens still cost
    2/8 CNY per million input/output tokens. Only valid timed responses contribute
    to linearly interpolated latency percentiles. Missing-direct counts answers
    on missing sources alone. Unsupported-direct also includes present sources
    whose evidence was incompletely delivered. Extra input metadata is ignored.
    """
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty list")
    by_variant = defaultdict(list)
    families = set()
    seen = set()
    for row in rows:
        _validate(row)
        key = (row["family"], row["variant"], row["missing"], row["rep"])
        if key in seen:
            raise ValueError("Duplicate calibration slot")
        seen.add(key)
        families.add(row["family"])
        by_variant[row["variant"]].append(row)
    # Valid domains and uniqueness make cardinality sufficient, even for a
    # completely absent family/variant combination in an otherwise full grid.
    if len(seen) != 4 * len(families) * len(by_variant):
        raise ValueError("Incomplete calibration matrix")
    return {name: _aggregate(by_variant[name], len(families)) for name in sorted(by_variant)}
