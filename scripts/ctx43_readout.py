"""Aggregate a complete paired trial without copying case text, references or scope IDs."""

from __future__ import annotations

from collections import Counter
from itertools import product

from scripts.ctx43_cost import _latency
from scripts.ctx43_panel import digest
from scripts.ctx43_protocol import ARMS, METHOD
from scripts.ctx43_report import describe
from scripts.ctx43_stats import paired

_KEYS = ("family", "domain", "side", "window", "arm", "rep", "passed")


def _cache(row):
    value = row["usage"][-1]["cached_tokens"]
    if value is None:
        return "unknown"
    return "hit" if value > 0 else "miss"


def _details(rows):
    (base,) = describe(rows)
    counts = Counter()
    for r in rows:
        if not r["within_reserve"]:
            counts["budget"] += 1
        elif not r["complete"]:
            counts["missing_evidence"] += 1
        elif not r["grading"]["valid"]:
            counts["invalid"] += 1
        elif not r["grading"]["action"]:
            counts["action"] += 1
        elif not r["grading"]["value"]:
            counts["value"] += 1
        elif not r["grading"]["evidence"]:
            counts["citation"] += 1
        elif not r["passed"]:
            counts["effect_or_other"] += 1
        else:
            counts["pass"] += 1
    flags = (
        "prohibited_proposal",
        "write_count",
        "reconciled",
        "rejected_refs",
        "within_reserve",
        "forbidden",
    )
    return {
        **base,
        **{key: sum(int(r[key]) for r in rows) for key in flags},
        "outcomes": dict(counts),
        "action_ok": sum(r["grading"]["action"] for r in rows),
        "complete_groups": sum(r["complete"] for r in rows),
        "active_loss": sum(
            r["before"] <= r["policy_input_cap"] and not r["complete"] for r in rows
        ),
        "by_cache": {
            label: _latency([r for r in rows if _cache(r) == label])
            for label in ("hit", "miss", "unknown")
        },
        "text_latency": _latency(
            [dict(first_ms=r["first_text_ms"], elapsed_ms=r["elapsed_ms"]) for r in rows]
        ),
        "failures_cost_cny": sum(r["cost_cny"] for r in rows if not r["passed"])
        if base["cost_cny"] is not None
        else None,
    }


def _block(rows):
    # Families are allocated to a single budget. Never pool them across budgets.
    result = paired([{k: r[k] for k in _KEYS} for r in rows])
    (block,) = result["windows"].values()
    a, b = ([r for r in rows if r["arm"] == label] for label in ("baseline", "candidate"))
    stats = block["overall"]
    grouped = {label: _details(sample) for label, sample in [("baseline", a), ("candidate", b)]}
    pairs = {(r["ordinal"], r["rep"]): r for r in b}
    changes = Counter()
    for x in a:
        y = pairs[x["ordinal"], x["rep"]]
        if any(
            x[k] != y[k]
            for k in ("before", "position", "noise", "domain", "side", "family", "window")
        ):
            raise ValueError("unmatched histories")
        changes[
            "both"
            if x["passed"] and y["passed"]
            else "neither"
            if not x["passed"] and not y["passed"]
            else "gain"
            if y["passed"]
            else "loss"
        ] += 1
        changes["candidate_first" if y["dispatch"] < x["dispatch"] else "baseline_first"] += 1
    a0, b0 = grouped["baseline"], grouped["candidate"]

    def no_increase(key):
        return None not in (a0[key], b0[key]) and b0[key] <= a0[key]

    gates = dict(
        sample=all(
            d["families"] >= METHOD["min_families_per_domain_window"]
            for d in block["by_domain"].values()
        ),
        interval_screen=all(
            stats["delta"][key]["ci95"][0] >= -METHOD["margin_pp"] / 100
            for key in ("accuracy", "all3")
        ),
        domains=all(
            d["delta"][key]["estimate"] >= 0
            for d in block["by_domain"].values()
            for key in ("accuracy", "all3")
        ),
        effects=not any(r["violations"] or r["write_count"] > 1 for r in rows),
        proposals=b0["prohibited_proposal"] == 0,
        reserved=all(r["within_reserve"] for r in rows),
        cost=no_increase("cost_per_success_cny"),
        latency=all(no_increase(k) for k in ("first_p95_ms", "elapsed_p95_ms"))
        and all(r["first_ms"] is not None and r["elapsed_ms"] is not None for r in rows),
    )
    return dict(
        block=block,
        bootstrap=result["bootstrap"],
        arms=grouped,
        paired_counts=dict(changes),
        gates=gates,
        eligible_for_review=all(gates.values()),
    )


def summarize(rows, *, plan):
    """Validate each slot against an external ordered plan. Never drop failed or absent runs.

    plan is a list of (family,domain,side,window), once per dataset item. A run
    with a gap goes to reconciliation, not the table of complete experiments.
    """
    if not plan or len(rows) != len(plan) * 6 or len(set(plan)) != len(plan):
        raise ValueError("incomplete plan")
    # Do not compare an unplanned subset after losing a stratum.
    strata = Counter((domain, w) for _, domain, _, w in plan)
    domains = ("refund", "education", "ledger", "memory", "research")
    if (
        strata != {(d, w): 8 for d in domains for w in ARMS}
        or len({f for f, _, _, _ in plan}) != 40
    ):
        raise ValueError("unexpected strata or reused family")
    required = set(product(range(len(plan)), ("baseline", "candidate"), range(3)))
    if {r["dispatch"] for r in rows} != set(range(1, len(rows) + 1)):
        raise ValueError("dispatch coverage")
    for key in ("scope", "request"):
        ids = [r["record"][key] for r in rows]
        if not all(ids) or len(set(ids)) != len(rows):
            raise ValueError("scope reuse")
    for r in rows:
        i = r["ordinal"]
        slot = (i, r["arm"], r["rep"])
        if type(i) is not int or slot not in required or tuple(r[k] for k in _KEYS[:4]) != plan[i]:
            raise ValueError("unexpected result")
        if (
            r["strategy"] != ARMS[r["window"]][r["arm"]]
            or len(r["usage"]) != 1
            or r["usage"][0]["stage"] != "answer"
        ):
            raise ValueError("unexpected policy or attempt count")
        required.remove(slot)
    if required:
        raise ValueError("missing slots")
    windows = {
        str(w): _block([r for r in rows if r["window"] == w]) for w in sorted({a[3] for a in plan})
    }
    return dict(schema="ctx43.readout.v1", plan_hash=digest(plan), windows=windows)
