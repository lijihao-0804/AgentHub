"""Read-only operational comparisons over authorized, newest-first voice views."""

import math
import re
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from uuid import UUID

from packages.evaluation.metrics import percentile

_MAX_COHORTS = 12
_TERMINAL = ("SUCCEEDED", "FAILED", "UNKNOWN_OUTCOME", "CANCELLED")


def session_evidence(rows: Iterable[tuple[tuple, datetime, dict]]) -> dict[str, int]:
    """Count observed fragments only. Private join keys never leave this function."""
    groups: dict[tuple, list[tuple[datetime, dict]]] = {}
    covered = 0
    for key, created, turn in rows:
        if turn["status"] not in _TERMINAL or None in key:
            continue
        groups.setdefault(key, []).append((created, turn))
        covered += 1

    counts = dict(
        covered_turns=covered,
        sessions=len(groups),
        multi_turn=0,
        with_non_success=0,
        practice=0,
        practice_to_review=0,
        repeat_checked=0,
        repeat_detected=0,
    )
    for group in groups.values():
        counts["multi_turn"] += len(group) > 1
        counts["with_non_success"] += any(t["status"] != "SUCCEEDED" for _, t in group)
        probes, reviews, repeats = [], [], []
        for created, turn in group:
            if turn["status"] != "SUCCEEDED":
                continue
            metrics = turn["metrics"]
            finished = metrics.get("practice_finished")
            if finished is False:
                probes.append(created)
            elif finished is True:
                reviews.append(created)
            if finished is not True and metrics.get("interview_mode") in ("project", "interview"):
                verdict = metrics.get("coaching_repeat")
                if type(verdict) is bool:
                    repeats.append(verdict)
        counts["practice"] += bool(probes or reviews)
        if probes and reviews and min(probes) < max(reviews):
            counts["practice_to_review"] += 1
        counts["repeat_checked"] += bool(repeats)
        counts["repeat_detected"] += any(repeats)
    return counts


def _number(value: object) -> bool:
    # Match the online rollup. The bounds also exclude infinities and NaN.
    return type(value) in (int, float) and 0 <= value < 1e12


def _summarize(version: str, profile: str, rows: list[dict]) -> dict:
    counts = Counter(row["status"] for row in rows)
    success = counts["SUCCEEDED"]
    failures = counts["FAILED"] + counts["UNKNOWN_OUTCOME"]
    eligible = success + failures
    failure_rate = failures / eligible if eligible else None

    first, server, costs = [], [], []
    for row in rows:
        metrics = row.get("metrics")
        if not isinstance(metrics, dict):
            continue
        # Even interrupted turns may incur charges. Never average a subset.
        cost = row.get("estimated_cny")
        if metrics.get("usage_complete") is True and _number(cost):
            costs.append(cost)
        if row["status"] != "SUCCEEDED":
            continue
        # A server timestamp cannot substitute for a client playback report.
        sound = metrics.get("first_sound_ms")
        if type(sound) is int and 0 <= sound <= 120_000:
            first.append(sound)
        audio = metrics.get("server_audio_ms")
        if _number(audio):
            server.append(audio)

    p95 = percentile(first, 0.95)
    reasons = []
    if len(first) < 5:
        reasons.append("sample")
    if len(first) * 5 < success * 4:
        reasons.append("coverage")
    # Sparse evidence takes precedence, but retain observed risks for review.
    insufficient = bool(reasons)
    if failure_rate is not None and failure_rate > 0.05:
        reasons.append("failure")
    if p95 is not None and p95 > 2500:
        reasons.append("latency")
    if counts["UNKNOWN_OUTCOME"]:
        reasons.append("unknown")

    return {
        "agent_version_id": version,
        "profile_hash": profile,
        "total": len(rows),
        "success": success,
        "first_p50_ms": percentile(first, 0.50),
        "first_p95_ms": p95,
        "failure_rate": failure_rate,
        "first_n": len(first),
        "server_p50_ms": percentile(server, 0.50),
        "mean_cost_cny": math.fsum(costs) / len(rows) if len(costs) == len(rows) else None,
        "gate": "insufficient" if insufficient else "review" if reasons else "within",
        "reasons": reasons,
    }


def build_cohorts(turns: list[dict]) -> list[dict]:
    """Select the 12 most recent version/profile pairs, then include all their rows."""
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in turns:
        version = row.get("agent_version_id")
        profile = row.get("profile_hash")
        if (
            row.get("status") not in _TERMINAL
            or not isinstance(version, str)
            or not isinstance(profile, str)
            or not re.fullmatch("[0-9a-f]{64}", profile)
        ):
            continue
        try:
            key = (str(UUID(version)), profile)
        except ValueError:
            continue
        if key in groups or len(groups) < _MAX_COHORTS:
            groups.setdefault(key, []).append(row)
    return [_summarize(version, profile, rows) for (version, profile), rows in groups.items()]
