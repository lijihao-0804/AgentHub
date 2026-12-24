"""Offline InterviewForge V3 rollups. Accept only de-identified scoring units."""

import argparse
import json
import math
import re
import sys
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

type Row = dict[str, Any]

_PLAN = {"id", "split", "modality"}
_SPLITS = ("core", "transfer")
_MODALITIES = ("text", "ui", "voice")
_TIMES = {
    "first_text_ms": ("text", "ui"),
    "render_ms": ("ui",),
    "server_ttft_ms": ("text", "ui"),
    "first_sound_ms": ("voice",),
}
_RESULT = _PLAN | {"verdict", "business_success"} | _TIMES.keys()
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def _index(rows: Iterable[Row], *, planning: bool) -> dict[str, Row]:
    indexed = {}
    for row in rows:
        if type(row) is not dict or row.keys() - (_PLAN if planning else _RESULT):
            raise ValueError("expected a de-identified object with allowlisted fields")
        key = row.get("id")
        if type(key) is not str or not _ID.fullmatch(key):
            raise ValueError("invalid id")
        if key in indexed:
            raise ValueError("duplicate id")
        if planning:
            _check_group(row)
        elif row.get("verdict") not in ("pass", "fail", "error", "unknown"):
            raise ValueError("invalid verdict")
        indexed[key] = row.copy()
    return indexed


def _check_group(row: Row) -> None:
    if row.get("split") not in _SPLITS or row.get("modality") not in _MODALITIES:
        raise ValueError("invalid split or modality")


def _validate_result(row: Row) -> None:
    _check_group(row)
    if row.get("business_success") is not None and type(row["business_success"]) is not bool:
        raise ValueError("business_success must be boolean or null")
    for field, modalities in _TIMES.items():
        value = row.get(field)
        if value is None:
            continue
        if row["modality"] not in modalities:
            raise ValueError("timing does not match modality")
        if field == "first_sound_ms":
            if type(value) is not int or not 0 <= value <= 120_000:
                raise ValueError("invalid client playback timing")
        elif type(value) not in (int, float) or not 0 <= value < 2**63:
            raise ValueError("invalid text or render timing")


def _wilson(passed: int, n: int) -> list[float] | None:
    if not n:
        return None
    z = 1.959963984540054
    center = passed + z**2 / 2
    half = z * math.sqrt(passed * (n - passed) / n + z**2 / 4)
    return [
        (center - half) / (n + z**2) if passed else 0.0,
        (center + half) / (n + z**2) if passed < n else 1.0,
    ]


def _latency(rows: list[Row], field: str) -> Row:
    eligible = sum(row["modality"] in _TIMES[field] for row in rows)
    observed = sorted(row[field] for row in rows if row.get(field) is not None)
    n = len(observed)
    warning = None
    if not eligible:
        warning = "not_applicable"
    elif not n:
        warning = "no_observations"
    elif n < 20:
        warning = "insufficient_for_p95"
    return {
        "eligible": eligible,
        "n": n,
        "coverage": n / eligible if eligible else None,
        # Zero-based nearest-rank indices. No interpolation or imputation.
        "p50": observed[(50 * n - 1) // 100] if n else None,
        "p95": observed[(95 * n - 1) // 100] if n else None,
        "warning": warning,
    }


def _group(rows: list[Row]) -> Row:
    n = len(rows)
    # Only a planned unit with no matching result can lack a verdict.
    counts = Counter(row.get("verdict") for row in rows)
    outcomes = Counter(row.get("business_success") for row in rows)
    known = outcomes[True] + outcomes[False]
    return {
        "planned": n,
        "received": n - counts[None],
        "missing": counts[None],
        "passed": counts["pass"],
        "failed": counts["fail"],
        "errors": counts["error"],
        "unknown": counts["unknown"] + counts[None],
        "strict_pass_rate": counts["pass"] / n if n else None,
        "strict_pass_ci95": _wilson(counts["pass"], n),
        "coverage": (counts["pass"] + counts["fail"]) / n if n else None,
        "business": {
            "succeeded": outcomes[True],
            "failed": outcomes[False],
            "unknown": outcomes[None],
            "coverage": known / n if n else None,
            "success_rate": outcomes[True] / n if known else None,
            "joint_passed": sum(
                row.get("verdict") == "pass" and row.get("business_success") is True for row in rows
            ),
        },
        "latency": {field: _latency(rows, field) for field in _TIMES},
    }


def summarize(rows: Iterable[Row], *, plan: Iterable[Row] | None = None) -> Row:
    """Left join the full plan. Without a plan, callers must include untested units."""
    results = _index(rows, planning=False)
    if plan is None:
        units = list(results.values())
    else:
        planned = _index(plan, planning=True)
        for key, row in results.items():
            if key not in planned:
                raise ValueError("unplanned id")
            unit = planned[key]
            if any(row[field] != unit[field] for field in row.keys() & _PLAN):
                raise ValueError("result conflicts with plan")
            unit.update(row)
        units = list(planned.values())
    for unit in units:
        _validate_result(unit)
    return {
        "schema": "ifv3-stats-v1",
        "overall": _group(units),
        "by_split": {s: _group([u for u in units if u["split"] == s]) for s in _SPLITS},
        "by_modality": {m: _group([u for u in units if u["modality"] == m]) for m in _MODALITIES},
    }


def _unique_fields(pairs: list[tuple[str, Any]]) -> Row:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate JSON key")
    return row


def _jsonl(lines: Iterable[bytes]) -> Iterable[Row]:
    for line in lines:
        yield json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, help="de-identified plan JSONL (results on stdin)")
    args = parser.parse_args()
    try:
        rows = _jsonl(sys.stdin.buffer)
        if args.plan is None:
            result = summarize(rows)
        else:
            with args.plan.open("rb") as stream:
                result = summarize(rows, plan=_jsonl(stream))
        print(json.dumps(result, allow_nan=False))
    except (OSError, ValueError, RecursionError):
        # Never echo source lines, unknown fields, paths or unit ids.
        print("Invalid IFV3 input or unreadable plan.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
