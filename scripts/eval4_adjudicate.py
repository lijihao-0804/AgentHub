"""Replay immutable DEV ballots, performing extra inference only on supported disagreements."""

import json
from pathlib import Path

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.adjudication import ARBITER, review
from packages.evaluation.claim_audit import ATOMIC, DIRECT, VERSION, build_prompt, decide
from packages.evaluation.judge_comparison import compare_judges
from scripts.eval4_controls import build_controls, judge_input

SLOTS = frozenset({"context", "required"})


async def adjudicate(gateway, source: Path, output: Path) -> dict:
    rows = build_controls()
    method = canonical_json_hash([VERSION, DIRECT, ATOMIC, rows])
    if (source / "method.sha256").read_text(encoding="ascii") != method:
        raise ValueError("Wrong calibration version")
    output.mkdir(parents=True, exist_ok=False)
    outcomes = []
    reviews = 0
    cost = 0.0
    for i, record in enumerate(rows):
        task = judge_input(record)
        ballots = []
        for arm in ("baseline", "candidate"):
            vote = json.loads((source / f"{i:03d}-{arm}.json").read_text(encoding="utf8"))
            prompt = build_prompt(task, atomic=arm == "candidate")
            if vote["request_hash"] != canonical_json_hash(list(prompt)) or vote["invalid"]:
                raise ValueError("Missing or incompatible vote")
            ballots.append(vote["verdict"])
        verdict, reason = review(task, SLOTS, *ballots)
        extra = None
        if reason == "REVIEW_NEEDED":
            _, user = build_prompt(task, atomic=False)
            extra = await gateway.ask(
                canonical_json_hash([method, ARBITER, i]), ARBITER, user, max_tokens=128
            )
            final = decide(task, extra["text"], atomic=False)
            verdict, reason = review(task, SLOTS, *ballots, arbiter=final["verdict"])
            reviews += 1
            cost += float(extra["cost_cny"])
        row = {k: record[k] for k in ("case_id", "family_id", "domain", "expected")}
        row.update(baseline=ballots[0], candidate=verdict, reason=reason)
        outcomes.append(row)
        with (output / f"{i:03d}.json").open("x", encoding="utf8") as fh:
            json.dump(
                dict(row, third_hash=canonical_json_hash(extra["text"]) if extra else None), fh
            )
    report = compare_judges(outcomes)
    report["execution"] = {
        "reused_pairs": len(rows),
        "extra_calls": reviews,
        "extra_estimated_cny": round(cost, 8),
    }
    (output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    return report
