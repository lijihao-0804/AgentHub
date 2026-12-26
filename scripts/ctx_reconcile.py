"""Read a frozen CTX49/50 short-context ledger without opening a gateway.

python -B -m scripts.ctx_reconcile --plan plan.json --ledger eval4.sqlite3 \
    --receipts receipts.json [--sha256 PLAN_DIGEST LEDGER_DIGEST RECEIPTS_DIGEST]

Use authorized, offline snapshots of one batch. The JSON inputs are trusted
projections, not raw prompts, provider responses or per-world business stores.
Plan: arms [baseline, candidate], repetitions, pairs [[domain, family], ...]
indexed by ordinal, and slots [{ordinal, arm, rep, request_hashes}]. Each list
of two SHA-256 request hashes follows the original decision order.
Receipts: decisions (ctx48_recovery rows) and trajectories (ctx49.dynamic.v1
rows plus the same ordered request_hashes). A graded pair may have only an
aggregate correct count. Never guess which of its decisions was correct.
No stored reservation means unsent only under the original reserve-before-send
protocol. An outstanding reservation does not prove that a call was sent.
"""

import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from math import isclose
from pathlib import Path

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ctx48_recovery import analyze
from scripts.ctx50_interruption import summarize


def _require(ok):
    if not ok:
        raise ValueError("Inconsistent frozen evaluation evidence")


def _unique(items):
    result = dict(items)
    _require(len(items) == len(result))
    return result


def _snapshot(path):
    # immutable avoids even SQLite's shared-memory side effects. Never ignore
    # uncheckpointed pages or a hot rollback journal by opening only the base.
    _require(path.is_file() and not path.is_symlink())
    for suffix in ("-wal", "-journal", "-shm"):
        _require(not path.with_name(path.name + suffix).exists())


def _ledger(path):
    _snapshot(path)
    uri = path.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        tables = db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND rootpage>0 "
            "AND name IN ('attempts','short_policy')"
        )
        _require({name for (name,) in tables} == {"attempts", "short_policy"})
        _require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)])
        policy = db.execute("SELECT singleton,ceiling,stopped FROM short_policy").fetchall()
        _require(len(policy) == 1)
        singleton, ceiling, stopped = policy[0]
        _require(singleton == 1 and stopped in (0, 1))
        _require(type(ceiling) is int and 2 <= ceiling <= 5000 and ceiling % 2 == 0)
        db.row_factory = sqlite3.Row
        rows = [
            dict(row)
            for row in db.execute(
                "SELECT request_hash,status,input_tokens,output_tokens,reserved_fen,cost_cny "
                "FROM attempts"
            )
        ]
    _require(len(rows) * 2 <= ceiling)
    costs = {}
    for row in rows:
        _require(row.pop("reserved_fen") == 2)
        cost = row.pop("cost_cny")
        if row["status"] == "SETTLED_ESTIMATE":
            incoming, outgoing = row["input_tokens"], row["output_tokens"]
            _require(type(incoming) is int and type(outgoing) is int)
            micro = 2 * incoming + 8 * outgoing
            _require(cost == f"0.{micro:06d}")
            costs[row["request_hash"]] = micro
        else:
            _require(cost is None)
    return rows, costs, bool(stopped)


def _coordinate(row):
    _require(type(row["ordinal"]) is int and type(row["rep"]) is int)
    _require(type(row["arm"]) is str)
    return row["ordinal"], row["arm"], row["rep"]


def _grid(plan):
    _require(set(plan) == {"arms", "repetitions", "pairs", "slots"})
    _require(all(type(plan[k]) is list for k in ("arms", "pairs", "slots")))
    arms, repetitions = tuple(plan["arms"]), plan["repetitions"]
    _require(len(arms) == 2 and all(type(a) is str for a in arms) and arms[0] != arms[1])
    _require(type(repetitions) is int and repetitions > 0)
    _require(all(type(pair) is list for pair in plan["pairs"]))
    pairs = [tuple(pair) for pair in plan["pairs"]]
    _require(len(plan["slots"]) == len(pairs) * 2 * repetitions)
    slots = {}
    for row in plan["slots"]:
        _require(set(row) == {"ordinal", "arm", "rep", "request_hashes"})
        ordinal, arm, rep = key = _coordinate(row)
        _require(0 <= ordinal < len(pairs) and arm in arms and 0 <= rep < repetitions)
        hashes = row["request_hashes"]
        _require(key not in slots and type(hashes) is list and len(hashes) == 2)
        slots[key] = hashes
    return slots, dict(episodes=len(pairs), arms=arms, repetitions=repetitions, pairs=pairs)


def _report(plan, ledger, receipts):
    slots, grid = _grid(plan)
    _require(set(receipts) == {"decisions", "trajectories"})
    _require(type(receipts["trajectories"]) is list)
    planned = [key for hashes in slots.values() for key in hashes]
    attempts, costs, stopped = _ledger(ledger)
    counts = analyze(planned, attempts, receipts["decisions"])
    occupied = {row["request_hash"] for row in attempts}
    # The dynamic runner awaits metering of decision one before starting two.
    _require(all(second not in occupied or first in costs for first, second in slots.values()))
    decisions = {r["request_hash"]: r["passed"] for r in receipts["decisions"]}
    scored = set(decisions)
    rows = []
    for receipt in receipts["trajectories"]:
        row = receipt.copy()
        hashes = row.pop("request_hashes")
        _require(slots.get(_coordinate(row)) == hashes and type(hashes) is list)
        _require(all(key in costs for key in hashes))
        observed = [decisions[key] for key in hashes if key in decisions]
        _require(sum(observed) <= row["correct"] <= sum(observed) + 2 - len(observed))
        cost = sum(costs[key] for key in hashes) / 1_000_000
        _require(isclose(row["cost_cny"], cost, rel_tol=0, abs_tol=1e-12))
        scored.update(hashes)
        rows.append(row)
    interruption = summarize(rows, **grid)
    overall = interruption["overall"]
    bounds = overall["trajectories"]
    lower, upper = bounds["delta_lower"], bounds["delta_upper"]
    return {
        "schema": "ctx.reconcile.v1",
        "planned": counts["planned"],
        "unreserved": counts["unreserved"],
        "unsent": counts["unreserved"],
        "occupied": len(occupied),
        "reserved_or_unknown": counts["reserved_or_unknown"],
        "settled_estimate": len(costs),
        "settled_without_receipt": len(costs) - len(scored),
        "scored": len(scored),
        "reserved_fen": 2 * len(attempts),
        "estimated_micro_cny": sum(costs.values()),
        "stopped": stopped,
        "complete": interruption["missing"] == 0,
        "missing_trajectories": interruption["missing"],
        "complete_prefix_repetitions": overall["complete_prefix_repetitions"],
        "trajectories": bounds,
        "all_reps": overall["all_reps"],
        "stable": overall["stable"],
        "delta_includes_zero": lower <= 0 <= upper,
        "descriptive_only": True,
        "recommendation_allowed": False,
        "new_billable_requests": 0,
    }


def _digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def reconcile(plan, ledger, receipts, *, sha256=None):
    """Return aggregates only. Caller supplies trusted pins when available."""
    try:
        paths = tuple(Path(p).absolute() for p in (plan, ledger, receipts))
        _require(all(p.is_file() and not p.is_symlink() for p in paths))
        _snapshot(paths[1])
        before = tuple(_digest(p) for p in paths)
        _require(sha256 is None or tuple(sha256) == before)
        frozen = json.loads(paths[0].read_bytes(), object_pairs_hook=_unique)
        scores = json.loads(paths[2].read_bytes(), object_pairs_hook=_unique)
        report = _report(frozen, paths[1], scores)
        _snapshot(paths[1])
        _require(before == tuple(_digest(p) for p in paths))
        return {**report, "pins_verified": sha256 is not None}
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        TypeError,
        LookupError,
        ArithmeticError,
        AttributeError,
        RecursionError,
    ):
        raise ValueError("Invalid or inconsistent frozen evaluation snapshot") from None


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid reconciliation arguments. Use --help for the input contract.\n")


def main(argv=None):
    parser = _Parser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    for option in ("plan", "ledger", "receipts"):
        parser.add_argument("--" + option, required=True)
    parser.add_argument("--sha256", nargs=3, metavar=("PLAN", "LEDGER", "RECEIPTS"))
    args = parser.parse_args(argv)
    try:
        report = reconcile(**vars(args))
    except ValueError:
        print("Invalid or inconsistent frozen evaluation snapshot", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
