"""Run each check once, streaming its output. Persist only safe timing metadata."""

import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from uuid import uuid4

from .test_plan import ROOT

HISTORY = ROOT / ".agenthub/dev"


def valid_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def run(task: str, steps, *, dry_run=False, retry_of: str | None = None) -> int:
    if retry_of is not None and not valid_id(retry_of):
        raise ValueError("Invalid retry invocation ID")
    started = datetime.now(UTC)
    clock = time.monotonic()
    invocation_id = uuid4().hex
    steps = list(steps)
    records = []
    code = 0
    for label, argv in steps:
        if dry_run:
            # Preview the plan without printing local paths or user inputs.
            preview = "planned"
            if tuple(argv[1:3]) == ("-m", "pytest"):
                targets = sum(
                    str(arg) == "tests/unit" or str(arg).startswith("tests/unit/")
                    for arg in argv[3:]
                )
                preview = f"pytest tests/unit/ targets={targets}"
            print(f"[{label}] {preview}")
            continue
        print(f"\n>>> {label}", flush=True)
        begin = datetime.now(UTC)
        tick = time.monotonic()
        try:
            code = subprocess.run(argv, cwd=ROOT).returncode
        except OSError:
            print(f"Cannot start {label}", file=sys.stderr)
            code = 127
        except KeyboardInterrupt:
            code = 130
        elapsed = round(time.monotonic() - tick, 3)
        records.append(
            {
                "name": label,
                "started_at": begin.isoformat(),
                "ended_at": datetime.now(UTC).isoformat(),
                "duration_s": elapsed,
                "exit_code": code,
                "cost_cny": 0 if task == "evaluate" else None,
                "cost_source": "offline_policy" if task == "evaluate" else "unknown",
            }
        )
        print(f"<<< {label}  {elapsed:.2f}s  exit={code}", flush=True)
        if code:
            break
    if dry_run or not records:
        return 0
    data = {
        "schema_version": 2,
        "invocation_id": invocation_id,
        "retry_of": retry_of,
        "planned_steps": len(steps),
        "task": task,
        "started_at": started.isoformat(),
        "ended_at": datetime.now(UTC).isoformat(),
        "duration_s": round(time.monotonic() - clock, 3),
        "exit_code": code,
        "steps": records,
    }
    HISTORY.mkdir(parents=True, exist_ok=True)
    path = HISTORY / f"{started:%Y%m%dT%H%M%S%fZ}-{invocation_id}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    print(f"Run record: {path}")
    return code
