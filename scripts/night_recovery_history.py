"""Recount the immutable E2.5 matrix. Never execute historical replay strategies."""

import json
import subprocess
from collections import Counter
from itertools import product

SOURCE = "9069214a6d59e48c30d7539064ad2c1b73aa07a7"
ROOT = "docs/reviews/evidence/exp-e25/runtime_matrix"


def read(suffix):
    path = ROOT + suffix
    blob = subprocess.check_output(["git", "show", f"{SOURCE}:{path}"])
    if blob != subprocess.check_output(["git", "show", f"45600510:{path}"]):
        raise ValueError("historical artifacts diverged")
    return blob


def recount():
    rows = [json.loads(line) for line in read("_rows.jsonl").splitlines()]
    summary = json.loads(read(".json"))
    dimensions = ("fault", "strategy", "capability")
    expected = set(product(("F3", "F5", "F6", "F7"), "BCDE", ("T1", "T2", "T3")))
    cells = {tuple(c[d] for d in dimensions): c for c in summary["cells"]}
    if cells.keys() != expected or len(summary["cells"]) != 48 or len(rows) != 960:
        raise ValueError("matrix mismatch")
    arms = {s: Counter() for s in "BCDE"}
    manual = Counter()
    totals = Counter()
    for key, cell in cells.items():
        group = [r for r in rows if tuple(r[d] for d in dimensions) == key]
        if len(group) != 20 or {r["rep"] for r in group} != set(range(20)):
            raise ValueError(key)
        counts = Counter()
        for row in group:
            n = row["ticket_count"]
            if not all(row[k] for k in ("executed", "planned", "fault_injected")):
                raise ValueError(row["trial_id"])
            if row["manual_required"]:
                manual["/".join(key)] += 1
            counts.update(
                auto_recovered=int(n == 1 and not row["manual_required"]),
                duplicate_write=int(n > 1),
                manual_required=int(row["manual_required"]),
                unrecovered=int(n == 0 and not row["manual_required"]),
            )
            arms[key[1]].update(writes=row["http_write_requests"], extra=max(0, n - 1))
        if any(cell[k] != v for k, v in counts.items()):
            raise ValueError(key)
        arms[key[1]].update(counts)
        totals.update(counts)
    if totals != summary["overall"]:
        raise ValueError("overall mismatch")
    return dict(source=SOURCE, arms=arms, manual=manual, totals=totals)


if __name__ == "__main__":
    print(json.dumps(recount(), indent=2))
