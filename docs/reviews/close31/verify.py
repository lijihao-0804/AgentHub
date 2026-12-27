"""Check close31 aggregate arithmetic. Never load private receipts or dispatch models."""

import json
import math
from decimal import Decimal
from pathlib import Path


def load(name):
    return json.loads(Path(__file__).with_name(name + ".json").read_text(encoding="utf8"))


def require(ok, field):
    if not ok:
        raise ValueError(f"Inconsistent aggregate: {field}")


def retrieval(name):
    report = load(name)
    total = report["all"]
    groups = report.get("by_hops", {})
    for block in (total, *groups.values()):
        n = block["n"]
        require(n > 0 and n == sum(block["pool_sizes"].values()), "pool sizes")
        for key in ("bm25", "bridge", "chain"):
            row = block[key]
            require(row["complete"] + row["budget_loss"] == row["pre_complete"], "delivery")
            require(
                row["pre_complete"] + row["ranking_miss"] + block.get("pool_miss", 0) == n,
                "retrieval stages",
            )
            require(0 <= row["support_em"] <= row["complete"] <= n, "supports")
            if groups and block is total:
                count = sum(g[key]["complete"] for g in groups.values())
                require(count == row["complete"], "hop total")
        for pair, results in block["paired"].items():
            a, b = pair.split("_vs_")
            counts = results["complete"]
            require(counts["wins"] + counts["ties"] + counts["losses"] == n, pair)
            delta = block[a]["complete"] - block[b]["complete"]
            require(delta == counts["wins"] - counts["losses"], pair)
            require(math.isclose(delta / n, counts["delta"], abs_tol=1e-9), "paired delta")
    return round(100 * total["paired"]["chain_vs_bm25"]["complete"]["delta"], 2)


def trials(metrics, calls):
    require(sum(x["n"] for x in metrics["navtest"].values()) == calls["navtest"], "intent")
    for key in ("ivtest", "nvtest", "pvtest"):
        audit = metrics[key]["audit"]
        runs = audit["sequences"]
        require(audit["planned"] == calls[key] == runs * 6, "six calls per sequence")
        require(audit["valid"] <= audit["admitted"] <= calls[key], "protocol")
        require(2 * audit["both_sequences"] <= audit["all_pass"] <= min(audit["steps"]), key)
        for arm in metrics[key]["arms"].values():
            labels = ("match", "unknown", "conflict")
            require(arm["n"] == 4 * runs == sum(arm[x] for x in labels), key)
            require(arm["ok"] == sum(arm[x + "_ok"] for x in labels), "label totals")
            require(2 * arm["repeat_pass"] <= arm["ok"] <= arm["n"], "twice correct")
    failures = 0
    for key, prefixes in (("ragtest", ("dev.0.", "fresh.0.")), ("ztest", ("all.",))):
        cases = [r for k, r in metrics[key].items() if k.startswith(prefixes)]
        require(sum(row["n"] for row in cases) == calls[key], "reader budget")
        for row in cases:
            require(
                row["joint"] <= min(row["answer_em"], row["citation_em"], row["complete"]),
                "answer with supporting citations",
            )
            require(row["joint"] <= row["valid"] <= row["n"], "reader outputs")
            failures += row["n"] - row["valid"]
    return failures


def delivery():
    report = load("release-aggregate")
    site, platform = report["site"], report["platform"]
    count = site["counts"]["new_generations"]
    require(count == len(site["widths"]) * site["independent_conditions"], "control conditions")
    for key in (
        "joined",
        "runs",
        "turns",
        "requests",
        "revoked",
        "success",
        "expected_version",
        "one_step",
        "usage",
    ):
        require(platform[key] == count, key)
    for key in ("input", "output"):
        require(site["counts"][key + "_tokens"] == platform[key + "s"], key)
    require(len(site["replays"]) == len(site["widths"]), "replay coverage")
    for r in site["replays"]:
        require(r["same_key_read"] and r["final_equal"], "replay result")
        require(
            r["new_run"] == r["incremental_charge"] == r["new_assistant_messages"] == 0, "replay"
        )
    require(
        site["retired"]["delivered"] == site["retired"]["detached"] == platform["threads"], "revoke"
    )
    require(
        site["retired"]["pending_revocations"] == site["retired"]["active_sessions"] == 0, "cleanup"
    )
    return count


def main():
    data = load("metrics")
    rows = data["metering"]
    calls = {entry["name"]: entry["calls"] for entry in rows}
    require(len(calls) == len(rows), "duplicate metering group")
    micro = sum(2 * r["input"] + 8 * r["output"] for r in rows)
    estimate = sum(Decimal(str(r["est_cny"])) for r in rows)
    require(estimate * 1_000_000 == micro, "estimated cost")
    reserved = sum(r["reserved_fen"] for r in rows)
    require(reserved == 5 * sum(calls.values()) <= 5000, "budget")
    print(
        json.dumps(
            {
                "complete_delta_pp": {k: retrieval(k) for k in ("musique", "scifact")},
                "reader_invalid": trials(data["metrics"], calls),
                "bailian_calls": sum(calls.values()),
                "estimated_cny": str(estimate),
                "live_generations": delivery(),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
