"""Summarize recorded real HTTP streaming; keep cold and approval samples separate."""

import json
import math
from collections import Counter
from decimal import Decimal
from pathlib import Path

from benchmarks.evaluation.artifacts import write_json_atomic
from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.metrics import percentile


def _valid_ms(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def _metrics(rows, *, raw):
    values = {"client_ttft_ms": [], "server_ttft_ms": [], "http_duration_ms": []}
    for row in rows:
        client = row.get("client_ttft_ms")
        timing = row.get("server_timing")
        server = timing.get("server_ttft_ms") if isinstance(timing, dict) else None
        if raw:
            client = row.get("raw_client_ttft_ms", client)
        elif row.get("server_first_delta_visible") is not True:
            server = None
        values["client_ttft_ms"].append(client)
        values["server_ttft_ms"].append(server)
        values["http_duration_ms"].append(row.get("http_duration_ms"))
    metrics = {}
    for field, samples in values.items():
        known = [v for v in samples if _valid_ms(v)]
        metrics[field] = {
            "known": len(known),
            "missing": len(rows) - len(known),
            "p50": percentile(known, 0.5),
            "p95": percentile(known, 0.95),
        }
    return metrics


def summarize(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["status"] != "EXECUTED":
        raise ValueError("STREAM_RUN_NOT_FINISHED")
    groups = {}
    for name, rows in (
        (
            "direct_answer_cold_first",
            [c for c in data["cases"][:1] if c["group"] == "direct_answer"],
        ),
        ("direct_answer_warm", [c for c in data["cases"][1:] if c["group"] == "direct_answer"]),
        ("approval_wait", [c for c in data["cases"] if c["group"] == "approval_wait"]),
    ):
        accepted = [
            c
            for c in rows
            if c["status"] == "SUCCEEDED"
            and c.get("failure_code") is None
            and c.get("answer_accepted") is True
            and c.get("answer_rejection_reason") is None
            and _valid_ms(c.get("client_ttft_ms"))
        ]
        groups[name] = {
            "count": len(rows),
            "statuses": dict(Counter(c["status"] for c in rows)),
            "accepted_count": len(accepted),
            "unverified_count": sum("answer_accepted" not in c for c in rows),
            "metrics": _metrics(accepted, raw=False),
            "raw_metrics": _metrics(rows, raw=True),
        }
    return {
        "version": "real-http-stream-summary-v2",
        "raw_report_hash": canonical_json_hash(data),
        "groups": groups,
        "provider_calls": len(data["calls"]),
        "upper_estimated_cny": str(
            sum((Decimal(c["upper_estimated_cost_cny"]) for c in data["calls"]), Decimal(0))
        ),
        "percentile_method": "project percentile, linear interpolation",
        "limitations": data["limitations"]
        + [
            "cold means first request in new local service process, "
            "not controlled provider cold start",
            "metrics require a verified visible stream matching both terminal and stored output; "
            "raw_metrics include unverified legacy rows, failures and first nonempty deltas",
        ],
    }


if __name__ == "__main__":
    import sys

    path = Path(sys.argv[1])
    summary = summarize(path)
    write_json_atomic(path.with_suffix(".summary.json"), summary)
    print(json.dumps(summary))
