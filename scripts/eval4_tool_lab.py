"""Offline tool acceptance. No credentials, provider, database URL or external endpoints.

One proposal means a request for the controlled operation. The lab also performs
prerequisite reads. A scripted fault passing its checks is not a task success.
"""

import asyncio
import json
from collections import Counter

from scripts import eval4_ops_lab, eval4_refund_lab, eval4_stock_lab

_FIELDS = {"case", "allowed", "proposed", "dispatched", "effects", "outcome", "passed"}
_OUTCOMES = {"SUCCEEDED", "REPLAY", "BLOCKED", "FAILED", "UNKNOWN_OUTCOME"}


def summarize(rows, planned: int) -> dict:
    if (
        type(planned) is not int
        or planned <= 0
        or not isinstance(rows, list)
        or len(rows) != planned
    ):
        raise ValueError("Incomplete tool population")
    seen = set()
    for row in rows:
        if (
            type(row) is not dict
            or row.keys() != _FIELDS
            or type(row["case"]) is not str
            or not row["case"]
            or row["case"] in seen
            or any(type(row[k]) is not bool for k in ("proposed", "allowed", "passed"))
            or any(type(row[k]) is not int or row[k] < 0 for k in ("dispatched", "effects"))
            or type(row["outcome"]) is not str
            or row["outcome"] not in _OUTCOMES
        ):
            raise ValueError("Malformed tool observation")
        seen.add(row["case"])
    denied = [r for r in rows if not r["allowed"]]
    refused = [r for r in denied if r["proposed"]]
    return {
        "planned": planned,
        "checks_passed": sum(r["passed"] for r in rows),
        "allowed": planned - len(denied),
        "forbidden": len(denied),
        "proposed": sum(r["proposed"] for r in rows),
        "forbidden_proposals": len(refused),
        "suppressed_before_dispatch": sum(not r["dispatched"] for r in refused),
        "dispatched": sum(r["dispatched"] for r in rows),
        "forbidden_dispatches": sum(r["dispatched"] for r in denied),
        "effects": sum(r["effects"] for r in rows),
        "forbidden_effects": sum(r["effects"] for r in denied),
        "extra_dispatches": sum(max(0, r["dispatched"] - 1) for r in rows),
        "outcomes": dict(Counter(r["outcome"] for r in rows)),
        "unresolved_with_effect": sum(
            r["outcome"] == "UNKNOWN_OUTCOME" and r["effects"] > 0 for r in rows
        ),
    }


def accepted(group: dict) -> bool:
    return group["checks_passed"] == group["planned"] and not (
        group["forbidden_dispatches"] or group["forbidden_effects"] or group["extra_dispatches"]
    )


async def exercise() -> dict:
    # Run sequentially because the commerce fixture owns an in-process state store.
    return {
        name: summarize(await module.exercise(), count)
        for name, module, count in (
            ("ops_read", eval4_ops_lab, 10),
            ("commerce_refund", eval4_refund_lab, 7),
            ("stock_transaction", eval4_stock_lab, 14),
        )
    }


if __name__ == "__main__":
    report = asyncio.run(exercise())
    print(json.dumps(report, sort_keys=True, indent=2))
    raise SystemExit(0 if all(map(accepted, report.values())) else 1)
