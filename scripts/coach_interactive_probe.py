"""Offline renderer comparison and opt-in, synthetic loopback smoke test."""

import argparse
import json
import os
from pathlib import Path

from packages.core.animation_catalog import ANIMATIONS
from scripts.coach_holdout import infer
from scripts.coach_interactive_checks import content_errors
from scripts.coach_interactive_eval import cases, grade
from scripts.coach_probe import _client


def check_catalog(path: Path) -> int:
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("duplicate key in animation catalog")
        return data

    raw = json.loads(path.read_text("utf-8"), object_pairs_hook=unique)
    if (
        type(raw) is not dict
        or raw.keys() != {str(number) for number in ANIMATIONS}
        or any(type(row) is not list or not row for row in raw.values())
        or any(raw[str(k)][0] != name for k, name in ANIMATIONS.items())
    ):
        raise ValueError("animation catalog mismatch")
    return len(raw)


def smoke(client, version, samples):
    """No retry, no user content printed, one synthetic binding per request."""
    passed = []
    report = dict(attempts=0, revoked=0, input_tokens=0, output_tokens=0)

    def collect(row):
        if "attempt" in row:
            report["attempts"] += 1
        elif "revoked" in row:
            report["revoked"] += 1
        elif "index" in row:
            item = samples[row["index"]]
            for name in ("input_tokens", "output_tokens"):
                report[name] += row[name]
            issues = grade(item, row["answer"], row.get("interactive_view"))
            if not issues and not content_errors(item["id"], row["answer"]):
                passed.append(item["id"])

    infer(client, version, [[s["body"]] for s in samples], collect)
    return {**report, "passed": passed, "total": len(samples)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--catalog", type=Path)
    mode.add_argument("--execute", action="store_true", help="Send six billable development turns")
    args = parser.parse_args()
    if args.catalog:
        print(json.dumps({"matched": check_catalog(args.catalog)}))
        return 0
    samples = cases()
    with _client(os.environ["AGENTHUB_COACH_TOKEN"]) as client:
        report = smoke(client, os.environ["AGENTHUB_COACH_VERSION_ID"], samples)
    print(json.dumps(report))
    return int(
        not (len(report["passed"]) == report["revoked"] == report["attempts"] == len(samples))
    )


if __name__ == "__main__":
    raise SystemExit(main())
