"""Summarize completed invocations without adding concurrent wall times twice."""

import json
from collections import defaultdict
from datetime import datetime

from .runner import HISTORY


def active_seconds(runs: list[dict]) -> float:
    end = total = 0.0
    for run in sorted(runs, key=lambda r: r["started_at"]):
        start = datetime.fromisoformat(run["started_at"]).timestamp()
        stop = start + run["duration_s"]
        total += max(0, stop - max(start, end))
        end = max(end, stop)
    return total


def show(last: int) -> None:
    # Filenames contain start times. A slow parallel run may finish last.
    files = sorted(HISTORY.glob("*.json"), key=lambda p: p.stat().st_mtime_ns)
    runs = [json.loads(p.read_text(encoding="utf-8")) for p in files[-last:]]
    if not runs:
        print("No completed local runs.")
        return
    by_step = defaultdict(list)
    for run in runs:
        print(
            f"{run['started_at']}  {run['task']}  {run['duration_s']:.2f}s  exit={run['exit_code']}"
        )
        for step in run["steps"]:
            by_step[step["name"]].append(step)
    failures = sum(run["exit_code"] != 0 for run in runs)
    print(f"Active time {active_seconds(runs):.2f}s | failed runs {failures}/{len(runs)}")
    print("Step                         Runs  Fail  Total (s)  Max (s)")
    for name, steps in by_step.items():
        times = [s["duration_s"] for s in steps]
        failed = sum(s["exit_code"] != 0 for s in steps)
        print(f"{name:28} {len(steps):4} {failed:5} {sum(times):10.2f} {max(times):8.2f}")
    print("Local checks only. No provider cost or model wait measured.")
