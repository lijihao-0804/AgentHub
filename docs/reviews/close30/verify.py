"""Offline arithmetic checks for the published aggregate tables, no raw cases needed."""

import json
import math
import statistics
from pathlib import Path


def load(name):
    return json.loads(Path(__file__).with_name(name + ".json").read_text(encoding="utf8"))


def require(ok, name):
    if not ok:
        raise ValueError("Aggregate mismatch: " + name)


def retrieval():
    data = load("musique-aggregate")
    all_rows = data["all"]
    n = all_rows["n"]
    require(n == sum(x["n"] for x in data["by_hops"].values()), "hop denominator")
    require(n == sum(all_rows["pool_sizes"].values()), "candidate pools")
    for key in ("bm25", "bridge"):
        count = sum(group[key]["complete"] for group in data["by_hops"].values())
        require(count == all_rows[key]["complete"], "supports")
    both = all_rows["paired_complete"]
    require(sum(both.values()) == n, "pair count")
    a, b = (all_rows[key]["complete"] for key in ("bm25", "bridge"))
    require(b - a == both["wins"] - both["losses"], "pair delta")
    paired = load("musique-e45-paired")
    base, chosen, full = (paired["arms"][k] for k in ("R1", "R4.1", "R3"))
    effect = paired["paired"]["R4.1 - R1"]
    require(effect["wins"] + effect["losses"] + effect["ties"] == effect["n"], "answer pairs")
    for row in (base, chosen, full):
        require(row["calls"] == effect["n"] + row["selectors"], "selector calls")
    delta = chosen["answer_f1"] - base["answer_f1"]
    require(math.isclose(delta, effect["delta"]), "answer quality")
    savings = 1 - float(chosen["estimated_cny"]) / float(full["estimated_cny"])
    return {
        "all_supports": [a, b, n],
        "support_delta_pp": round((b - a) * 100 / n, 2),
        "answer_delta_vs_direct_pp": round(100 * delta, 2),
        "fewer_calls_vs_full_pct": round((1 - chosen["calls"] / full["calls"]) * 100, 2),
        "lower_cost_vs_full_pct": round(savings * 100, 2),
    }


def intent(d):
    result = {}
    for name, suite in d["arms"].items():
        old, new = suite["old"], suite["new"]
        for row in (old, new):
            require(row["n"] == 2 * suite["cases"], name + " trials")
            outcomes = (
                "correct",
                "wrong_fields",
                "invalid",
                "unnecessary",
                "false_accept",
                "misroute",
            )
            require(row["n"] == sum(row[key] for key in outcomes), name + " partition")
            for group in (
                row["language"].values(),
                row["by_gold"].values(),
                row["repeat"],
                row["dispatch_order"],
            ):
                for key in ("n", "correct", "invalid", "false_accept", "unnecessary"):
                    require(sum(x[key] for x in group) == row[key], name + " " + key)
            require(row["both_correct"] <= min(x["correct"] for x in row["repeat"]), "repeat")
            require(
                math.isclose((row["input"] * 2 + row["output"] * 8) / 1e6, row["estimate"]), "usage"
            )
            if "handoff" in row:
                h = row["handoff"]
                require(
                    h["planned_trials"] == h["reported_trials"] + h["missing_trials"], "planned"
                )
                require(
                    math.isclose(
                        h["strict_success_trials"] / h["planned_trials"], h["strict_success_rate"]
                    ),
                    "handoff",
                )
        pair = suite["paired"]
        require(
            sum(pair[k] for k in ("improved", "worse", "tied")) == suite["cases"],
            name + " case pairs",
        )
        delta = 100 * (new["correct"] - old["correct"]) / old["n"]
        require(abs(delta - pair["delta_pp"]) < 0.00051, "strict delta")
        gates = {k: new[k] >= old[k] for k in ("correct", "both_correct")}
        gates.update({k: new[k] <= old[k] for k in ("false_accept", "p95", "estimate")})
        gates["unnecessary"] = new["unnecessary"] < old["unnecessary"]
        if "handoff" in old:
            gates["handoff"] = (
                new["handoff"]["strict_success_trials"] >= old["handoff"]["strict_success_trials"]
            )
        require(
            gates == suite["gates"] and all(gates.values()) == suite["numeric_pass"],
            name + " gates",
        )
        result[name] = dict(
            correct=[old["correct"], new["correct"], old["n"]],
            failed_gates=[k for k, v in gates.items() if not v],
        )
    return result


def release(data):
    rows = data["by_width"]
    primary = data["primary"]
    n = primary["plan_denominator"]
    require({row["width"] for row in rows} == {390, 1280} and len(rows) == 2, "viewports")
    for source, target in (
        ("plans", "plan_denominator"),
        ("exact", "first_exact_fields"),
        ("nav_denominator", "all_navigation_eligible"),
        ("nav_reached", "all_navigation_hits"),
        ("direct_count", "direct_destinations"),
        ("visible_preview", "visible_proposal"),
        ("chat_final", "ordinary_chat_completed"),
    ):
        require(sum(row[source] for row in rows) == primary[target], "release " + source)
    for row in rows:
        require(row["plans"] == row["direct_count"] + row["visible_preview"], "presentation")
        require(0 <= row["nav_reached"] <= row["nav_denominator"] <= row["plans"], "navigation")
    times = data["first_visible_ms_sorted"]
    require(times == sorted(times) and len(times) == n > 0 and times[0] >= 0, "visible times")
    require(
        data["latency"]["first_destination_or_preview"]
        == dict(n=n, min=times[0], median=statistics.median(times), max=times[-1]),
        "release timing",
    )
    clicks = data["clicks"]
    require(
        clicks["matched_shortcuts_count"] == primary["shortcut_hits"]
        and clicks["savings_on_matched_only"]
        == clicks["old_route_reference_local"] - clicks["matched_shortcuts_total"],
        "shortcut savings",
    )
    require(
        not data["recovery"]["counted_in_primary"]
        and primary["first_exact_fields"] + primary["wrong_preview"] == n,
        "first answers only",
    )
    return {
        "first_plan": [primary["first_exact_fields"], n],
        "first_visible_median_ms": statistics.median(times),
        "matched_clicks_saved": clicks["savings_on_matched_only"],
    }


def audit():
    d = load("intent-aggregate")
    ledger = d["ali_meter"]
    batches = list(d["batches"].values())
    for key in ("input", "output"):
        require(sum(b[key] for b in batches) == ledger[key], key)
    require(sum(b["slots"] for b in batches) == ledger["booked_slots"], "slots")
    require(
        sum(b["reserved_fen"] for b in batches) / 100
        == ledger["reserved_cny"]
        <= ledger["cap_cny"],
        "reserve",
    )
    cost = (2 * ledger["input"] + 8 * ledger["output"]) / 1e6
    require(math.isclose(cost, ledger["known_estimate_cny"]), "estimate")
    accounted = sum(ledger[k] for k in ("measured_positive_use", "zero_use", "unknown_usage"))
    require(accounted == ledger["booked_slots"], "billing partition")
    return {
        "retrieval": retrieval(),
        "intent": intent(d),
        "release": release(load("release-aggregate")),
        "metered_estimate_cny": cost,
    }


if __name__ == "__main__":
    print(json.dumps(audit(), ensure_ascii=False, indent=2))
