"""One-shot blind DEV comparison over synthetic controls. No HOLDOUT access."""

import asyncio
import json
from pathlib import Path
from time import perf_counter

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.claim_audit import ATOMIC, DIRECT, VERSION, build_prompt, decide
from packages.evaluation.judge_comparison import compare_judges
from scripts.eval4_controls import build_controls, judge_input


async def calibrate(gateway, output: Path, *, pilot: bool = False) -> dict:
    """One call per isolated answer per arm. Save hashes and judgments, never model text."""
    controls = build_controls()
    if pilot:
        controls = controls[:4]
    method = canonical_json_hash([VERSION, DIRECT, ATOMIC, controls])
    arm_names = ("baseline", "candidate")
    group = "pilot" if pilot else "calibration"
    target = output / group
    target.mkdir(parents=True, exist_ok=False)
    (target / "method.sha256").write_text(method, encoding="ascii")
    semaphore = asyncio.Semaphore(4)
    start = perf_counter()

    async def one(index, row, arm):
        path = target / f"{index:03d}-{arm}.json"
        task = judge_input(row)
        atomic = arm == "candidate"
        system, user = build_prompt(task, atomic=atomic)
        async with semaphore:
            generation = await gateway.ask(
                f"{method}-{group}-{index}-{arm}", system, user, max_tokens=512
            )
            outcome = decide(task, generation["text"], atomic=atomic)
            record = dict(
                outcome,
                request_hash=canonical_json_hash([system, user]),
                response_hash=canonical_json_hash(generation["text"]),
                latency_ms=generation["latency_ms"],
                cost_cny=generation["cost_cny"],
            )
            with path.open("x", encoding="utf8") as f:
                json.dump(record, f)
            return record

    # Counterbalance arm order and never send paired examples together.
    jobs = [
        (i, a) for i in range(len(controls)) for a in (arm_names if i % 2 == 0 else arm_names[::-1])
    ]
    records = await asyncio.gather(*(one(i, controls[i], a) for i, a in jobs))
    outputs = dict(zip(jobs, records, strict=True))
    values = []
    for i, control in enumerate(controls):
        row = {k: control[k] for k in ("case_id", "family_id", "domain", "expected")}
        for name in arm_names:
            record = outputs[i, name]
            row[name] = record["verdict"]
            row[name + "_invalid"] = record["invalid"]
        values.append(row)
    report = compare_judges(values)
    report["execution"] = {
        "invalid_by_arm": {
            a: sum(int(r["invalid"]) for (i, k), r in outputs.items() if k == a) for a in arm_names
        },
        "estimated_cny": round(sum(float(r["cost_cny"]) for r in records), 8),
        "seconds": round(perf_counter() - start, 3),
        "protocol": VERSION,
        "method_hash": method,
        "calls": len(records),
    }
    (target / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8"
    )
    return report
