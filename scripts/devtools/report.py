"""Summarize completed invocations without adding concurrent wall times twice."""

import json
import math
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from .runner import HISTORY, valid_id


def _utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("Missing time zone")
    return stamp.astimezone(UTC)


def _duration(record):
    seconds = record["duration_s"]
    if type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError("Invalid elapsed time")
    return timedelta(seconds=seconds)


def active_seconds(runs: list[dict]) -> float:
    end = datetime.min.replace(tzinfo=UTC)
    total = timedelta()
    for start, duration in sorted((_utc(r["started_at"]), _duration(r)) for r in runs):
        stop = start + duration
        total += max(timedelta(), stop - max(start, end))
        end = max(end, stop)
    return total.total_seconds()


def _completion(run):
    start = _utc(run["started_at"])
    fallback = start + _duration(run)
    if not isinstance(run["steps"], list):
        raise ValueError("Invalid steps")
    for record, field in [(run, "task"), *((s, "name") for s in run["steps"])]:
        if type(record["exit_code"]) is not int or not re.fullmatch(
            r"[a-zA-Z0-9_:+.-]+", record[field]
        ):
            raise ValueError("Invalid check metadata")
        _duration(record)
    return _utc(run["ended_at"]) if run.get("ended_at") else fallback


def _latest(last):
    # A restored copy must not consume a slot. No identity can be inferred
    # from adjacent times or matching labels in pre-versioned records.
    unique = {}
    conflicts = set()
    invalid = copies = 0
    for path in HISTORY.glob("*.json"):
        try:
            run = json.loads(path.read_text(encoding="utf-8-sig"))
            completed = _completion(run)
            key = run.get("invocation_id")
            if key is None and "schema_version" not in run:
                key = json.dumps(run, sort_keys=True, allow_nan=False)
            elif not valid_id(key):
                raise ValueError("Invalid invocation ID")
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            invalid += 1
            continue
        if key in unique:
            if unique[key][1] != run:
                conflicts.add(key)
            else:
                copies += 1
        else:
            unique[key] = completed, run
    if invalid or copies or conflicts:
        print(
            f"Skipped: invalid {invalid}, duplicate copies {copies}, "
            f"conflicting IDs {len(conflicts)}"
        )
    keys = sorted(unique.keys() - conflicts, key=lambda k: (unique[k][0], k))
    return [unique[key][1] for key in keys[-last:]]


def show(last: int) -> None:
    runs = _latest(last)
    if not runs:
        print("No completed local runs.")
        return
    by_step = defaultdict(list)
    for run in runs:
        planned = run.get("planned_steps")
        if type(planned) is not int or planned < len(run["steps"]):
            planned = "unknown"
        retry = run.get("retry_of")
        offline = (
            run["task"] == "evaluate"
            and run["steps"]
            and all(
                s.get("cost_cny") == 0
                and s.get("cost_source", "offline_policy") == "offline_policy"
                for s in run["steps"]
            )
        )
        print(
            f"{_utc(run['started_at']).isoformat()}  {run['task']}  "
            f"{run['duration_s']:.2f}s  exit={run['exit_code']}"
            f"  id={run.get('invocation_id') or 'unknown'}"
            f"  retry_of={retry if valid_id(retry) else 'unknown'}"
            f"  steps={len(run['steps'])}/{planned}"
            f"  cost_cny={'0 (offline policy)' if offline else 'unknown'}  paid_cny=unknown"
        )
        for step in run["steps"]:
            by_step[step["name"]].append(step)
    failures = sum(run["exit_code"] != 0 for run in runs)
    print(f"Active time {active_seconds(runs):.2f}s | failed runs {failures}/{len(runs)}")
    failed_runs = [r for r in runs if r["exit_code"]]
    passed_runs = [r for r in runs if not r["exit_code"]]
    print(
        f"Total time {sum(r['duration_s'] for r in runs):.2f}s | "
        f"success active {active_seconds(passed_runs):.2f}s | "
        f"failed active {active_seconds(failed_runs):.2f}s (groups may overlap)"
    )
    print("Step                         Runs  Fail  Total (s)  Max (s)")
    for name, steps in by_step.items():
        times = [s["duration_s"] for s in steps]
        failed = sum(s["exit_code"] != 0 for s in steps)
        print(f"{name:28} {len(steps):4} {failed:5} {sum(times):10.2f} {max(times):8.2f}")
    print("Local checks only. No provider cost or model wait measured.")
