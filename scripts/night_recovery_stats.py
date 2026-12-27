"""Score only the fixed public development grid, never blind IDs."""

import argparse
import json
from collections import Counter
from math import ceil
from pathlib import Path
from statistics import mean

from scripts.night_recovery import FAULTS, development


def summarize(rows):
    def arm(name):
        data = [r[name] for r in rows]
        times = sorted(item["ms"] for item in data)
        return dict(
            auto=sum(x["auto"] for x in data),
            manual=sum(x["manual"] for x in data),
            status_pairs=sum(x["status_pair"] for x in data),
            false_confirmations=sum(x["false_confirmation"] for x in data),
            gets=sum(x["gets"] for x in data),
            mean_ms=round(mean(times), 3),
            p95_ms=times[ceil(len(times) * 0.95) - 1],
        )

    wins = sum(r["C"]["auto"] and not r["B"]["auto"] for r in rows)
    losses = sum(r["B"]["auto"] and not r["C"]["auto"] for r in rows)
    return dict(
        n=len(rows),
        B=arm("B"),
        C=arm("C"),
        win_loss_tie=[wins, losses, len(rows) - wins - losses],
        duplicates=sum(r["tickets"] > 1 for r in rows),
        writes=sum(r["writes"] for r in rows),
    )


def score(rows, reps):
    expected = {case["id"]: case for case in development(reps)}
    if len(rows) != len(expected) or {r["id"] for r in rows} != set(expected):
        raise ValueError("incomplete development grid")
    groups = {"all": rows, "sufficient": [], "insufficient": []}
    for row in rows:
        fault, label, _ = row["id"].split("/")
        if fault != row["fault"] or fault not in FAULTS:
            raise ValueError("fault mismatch")
        groups.setdefault(fault, []).append(row)
        groups.setdefault(label, []).append(row)
        # Pre-specified observation schedules, independent of candidate output.
        enough = label in ("immediate", "lag")
        groups["sufficient" if enough else "insufficient"].append(row)
        if row["tickets"] != 1 or row["writes"] != 1:
            raise ValueError("write invariant")
        for key in "BC":
            item = row[key]
            if (
                item["auto"] != item["ref_match"]
                or item["auto"] == item["manual"]
                or item["false_confirmation"]
                or (item["auto"] and not enough)
                or item["gets"] != len(item["statuses"])
                or item["gets"] > (2 if key == "B" else 3)
            ):
                raise ValueError("unsafe result")
    return {name: summarize(group) for name, group in groups.items()}


def read(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines()]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grid", type=Path)
    parser.add_argument("--reps", type=int, default=4)
    parser.add_argument("--journal", type=Path)
    args = parser.parse_args()
    output = score(read(args.grid), args.reps)
    if args.journal:
        output["journal"] = Counter(
            r["window"] + ("_verified" if r["verified"] else "_unknown") for r in read(args.journal)
        )
    print(json.dumps(output, indent=2))
