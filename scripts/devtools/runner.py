"""Run each check once, streaming its output. Persist only safe timing metadata."""

import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from uuid import uuid4

from .test_plan import ROOT

HISTORY = ROOT / ".agenthub/dev"


def run(task: str, steps, *, dry_run=False) -> int:
    started = datetime.now(UTC)
    clock = time.monotonic()
    records = []
    code = 0
    for label, argv in steps:
        if dry_run:
            print(f"[{label}] {subprocess.list2cmdline(argv)}")
            continue
        print(f"\n>>> {label}", flush=True)
        begin = datetime.now(UTC)
        tick = time.monotonic()
        try:
            code = subprocess.run(argv, cwd=ROOT).returncode
        except OSError as exc:
            print(f"Cannot start {label}: {exc}", file=sys.stderr)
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
            }
        )
        print(f"<<< {label}  {elapsed:.2f}s  exit={code}", flush=True)
        if code:
            break
    if dry_run or not records:
        return 0
    data = {
        "task": task,
        "started_at": started.isoformat(),
        "ended_at": datetime.now(UTC).isoformat(),
        "duration_s": round(time.monotonic() - clock, 3),
        "exit_code": code,
        "steps": records,
    }
    HISTORY.mkdir(parents=True, exist_ok=True)
    path = HISTORY / f"{started:%Y%m%dT%H%M%S%fZ}-{uuid4().hex[:8]}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    print(f"Run record: {path}")
    return code
