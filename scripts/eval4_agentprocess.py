"""Replay human consensus in RUCBM AgentProcessBench. No model, agent or tool calls.

Source: https://huggingface.co/datasets/LulaCola/AgentProcessBench (MIT).
See https://arxiv.org/abs/2603.14465 and the authors' annotation guide.
Final delivery is a separate label, not an observed commit or an independent
second expert ballot. Five traces per task are different generators.
"""

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

if __name__ == "__main__" and not __package__:
    # Direct script invocation starts with scripts/ rather than the repository root.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from packages.core.canonical.json_parse import load_unique_json
from scripts.eval4_public_bytes import read_public_bytes

REVISION = "cd81f326aece8b0a3f6359e20df370690d3a98bf"
FILES = {
    "bfcl": "6aee0b71eff7feb872c6b54d962f8831b56f7bebf770cba9cb657f219afb6fe5",
    "gaia_dev": "f7b75c668fc1e6ad943e8f6d93a21a9a8f5f076841e1230e1ed2fc6d05ce8192",
    "hotpotqa": "160eef2ded872d8dc6ddf4cee5752295fda691b6a9e99b5bafc2d484e6309c57",
    "tau2": "6f22818ff88822512767fe735f56e7b78bed4b9aaf26959144feb92f127e1e95",
}
_ROWS = ("all_positive", "neutral_no_error", "has_error")
_COLUMNS = {1: "positive", 0: "undetermined", -1: "negative"}


def _read(root, name):
    # Store each downloaded <source>/test.jsonl as <source>.jsonl.
    raw = read_public_bytes(
        root, name + ".jsonl", limit=40_000_000, sha256=FILES[name], mismatch="Edition mismatch"
    )
    return [load_unique_json(line.decode("utf8")) for line in raw.splitlines()]


def _outcome(row):
    messages, labels, final = row["messages"], row["step_labels"], row["final_label"]
    if type(messages) is not list or type(labels) is not dict or not labels:
        raise ValueError("Expected assistant steps")
    positions = [str(i) for i, m in enumerate(messages) if m["role"] == "assistant"]
    if labels.keys() != set(positions) or any(
        type(x) is not int or x not in _COLUMNS for x in (*labels.values(), final)
    ):
        raise ValueError("Unaligned human annotations")
    return tuple(labels[k] for k in positions), final


def _families(rows, *, expected=50):
    seen = set()
    families = defaultdict(dict)
    sources = {}
    for row in rows:
        idx, q, i = row["total_index"], row["query_index"], row["sample_index"]
        if (
            any(type(v) is not int for v in (idx, q, i))
            or idx in seen
            or i not in range(5)
            or i in families[q]
        ):
            raise ValueError("Invalid or repeated trace")
        group = (row["data_source"], row["question"])
        if sources.setdefault(q, group) != group:
            raise ValueError("Task changed across generators")
        seen.add(idx)
        families[q][i] = _outcome(row)
    if len(families) != expected or any(len(items) != 5 for items in families.values()):
        raise ValueError("Incomplete frame")
    return [tuple(items.values()) for items in families.values()]


def _summary(families):
    cross = {r: dict.fromkeys(_COLUMNS.values(), 0) for r in _ROWS}
    first = Counter()
    assistant = Counter()
    last = Counter()
    per_family = Counter()
    for group in families:
        result = Counter()
        for steps, final in group:
            count = Counter(steps)
            assistant.update(count)
            error = -1 in count
            row = "has_error" if error else "neutral_no_error" if 0 in count else "all_positive"
            cross[row][_COLUMNS[final]] += 1
            if final == 0:
                continue
            result["judged"] += 1
            result["positive"] += final == 1
            result["error_then_positive"] += error and final == 1
            if steps[-1] == 1:
                last["positive"] += 1
                last["earlier_error"] += error
                last["delivery_negative"] += final == -1
            if error:
                k = steps.index(-1) + 1
                first["has_error"] += 1
                first["first_step"] += k == 1
                first["before_last"] += k < len(steps)
                first["before_last_positive_delivery"] += k < len(steps) and final == 1
        per_family["total"] += 1
        per_family["fully_judged"] += result["judged"] == 5
        per_family["at_least_one_positive"] += result["positive"] > 0
        per_family["all_five_positive"] += result["positive"] == 5
        per_family["mixed_known_deliveries"] += 0 < result["positive"] < result["judged"]
        per_family["any_error_then_positive"] += result["error_then_positive"] > 0
    return {
        "trajectories": sum(sum(row.values()) for row in cross.values()),
        "families": dict(per_family),
        "assistant_steps": {
            name: assistant[k] for k, name in ((1, "positive"), (0, "neutral"), (-1, "negative"))
        },
        "process_by_delivery": cross,
        "first_error_known_delivery": dict(first),
        "last_assistant_known_delivery": dict(last),
    }


def replay_directory(root: Path):
    groups = {k: _families(_read(root, k)) for k in FILES}
    return {
        "method": "agentprocess-consensus-v1",
        "revision": REVISION,
        "internal_calibration": False,
        "sources": {k: _summary(g) for k, g in groups.items()},
        "overall": _summary(
            [group for groups_for_source in groups.values() for group in groups_for_source]
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    try:
        data = replay_directory(parser.parse_args(argv).directory)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        print("Cannot validate pinned AgentProcessBench release", file=sys.stderr)
        return 2
    print(json.dumps(data, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
