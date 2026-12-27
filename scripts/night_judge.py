"""Blind JSONL scoring. No provider calls or production writes."""

import argparse
import json
from collections import Counter
from pathlib import Path

from packages.evaluation.scoring.night_judge import ARMS, predict, review_task


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _read(path):
    items = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        row = json.loads(line, object_pairs_hook=_unique)
        key = row["id"]
        if not isinstance(key, str) or not key.strip() or key in items:
            raise ValueError("invalid or duplicate id")
        items[key] = row
    return items


def summarize(rows, labels):
    if not rows or len(rows) != len(labels) or {x["id"] for x in rows} != set(labels):
        raise ValueError("incomplete pairing")
    if any(label not in ("PASS", "FAIL", "UNKNOWN") for label in labels.values()):
        raise ValueError("invalid reference")
    result = {
        "n": len(rows),
        "routed": sum(x["route"] for x in rows),
        "accepted": sum(x["review_accepted"] for x in rows),
        "labels": dict(Counter(labels.values())),
    }
    for arm in ARMS:
        pairs = Counter((labels[x["id"]], x[arm]) for x in rows)
        result[arm] = {
            "detected": pairs["FAIL", "FAIL"],
            "missed_pass": pairs["FAIL", "PASS"],
            "false_reject": pairs["PASS", "FAIL"],
            "correct_pass": pairs["PASS", "PASS"],
            "unknown_on_fail": pairs["FAIL", "UNKNOWN"],
            "unknown_on_pass": pairs["PASS", "UNKNOWN"],
            "unknown": sum(x[arm] == "UNKNOWN" for x in rows),
        }
    return result


def _write(path, rows):
    with path.open("x", encoding="utf-8") as stream:
        for row in rows:
            print(json.dumps(row, ensure_ascii=False, allow_nan=False), file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("input", "output", "reviews", "tasks", "labels", "summary"):
        parser.add_argument("--" + key, type=Path, required=key in ("input", "output"))
    args = parser.parse_args()
    if bool(args.labels) != bool(args.summary):
        parser.error("pair --labels with --summary")
    items = _read(args.input)
    reviews = _read(args.reviews) if args.reviews else {}
    if not items or reviews.keys() - items.keys():
        raise ValueError("empty input or unrelated review")
    rows = [predict(item, reviews.get(k)) for k, item in items.items()]
    if any(x["id"] in reviews and not x["review_accepted"] for x in rows):
        raise ValueError("stale, invalid or ineligible review")
    if args.labels:
        labels = {k: v["label"] for k, v in _read(args.labels).items()}
        stats = summarize(rows, labels)
    _write(args.output, rows)
    if args.tasks:
        _write(
            args.tasks,
            (review_task(items[x["id"]]) for x in rows if x["route"] and not x["review_accepted"]),
        )
    if args.summary:
        _write(args.summary, [stats])


if __name__ == "__main__":
    main()
