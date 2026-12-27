"""Read only public aggregate counts and cross-check the close32 report."""

import json
from decimal import Decimal
from pathlib import Path


def require(ok: bool, name: str) -> None:
    if not ok:
        raise ValueError(name)


def check(d: dict) -> None:
    iv = d["interview"]
    n = iv["family_n"]
    require(2 * 2 * 6 * n == iv["formal_calls"], "project plan")
    for record in iv["scores"].values():
        stages = record["stages"]
        require(
            sum(stages[:4]) == record["success"]
            and sum(stages[:3]) == sum(record["per_rep"])
            and sum(stages) <= record["valid"] <= record["n"] == 12 * n,
            "project repetitions",
        )
    scores = iv["scores"]
    difference = (scores["bound"]["success"] - scores["measured"]["success"]) / (8 * n)
    require(abs(difference - iv["paired"]["difference"]) < 1e-9, "paired difference")

    lookup = d["retrieval"]
    count = lookup["all"]["n"]
    require(d["review"]["good"] == [2 * count] * 2 and not d["review"]["unresolved"], "panel")
    for arm in ("bm25", "chain", "adaptive", "bridge", "han"):
        for field in (arm, arm + "Hits"):
            total = lookup["all"][field]
            require(total == sum(lookup[f"hop{i}"][field] for i in range(1, 5)), "hop strata")
            require(total == lookup["en"][field] + lookup["zh"][field], "locale strata")
    whole = lookup["all"]
    require(whole["bm25"] + whole["rescued"] - whole["displaced"] == whole["adaptive"], "swaps")
    public = d["public"]
    mq = public["musique"]["all"]
    require(mq["protected"] == mq["n"], "direct delivery")
    for arm in ("bm25", "chain"):
        pair = mq["paired"]["adaptive_vs_" + arm]["complete"]
        require(pair["wins"] + pair["losses"] + pair["ties"] == mq["n"], "public pairs")
        require(
            mq[arm]["complete"] + pair["wins"] - pair["losses"] == mq["adaptive"]["complete"],
            "public wins",
        )
    for split in ("train", "test"):
        require(not public[split]["all"]["adaptive"]["bm25_first_displaced"], "first shifted")

    readers = d["reader"]
    for arm, result in readers.items():
        direct = "bm25" if arm == "base" else "adaptive"
        require(result["n"] == result["valid"] + result["invalid"] == 4 * count, "reader plan")
        require(result["joint"] <= result["complete_n"] == 2 * whole[direct], "delivered")
        require(sum(s["joint"] for s in result["strata"].values()) == result["joint"], "joint")
        for metric in ("unsupported", "abstained"):
            key = "missing_direct" if metric == "unsupported" else "missing_rejected"
            groups = d["reader_postmortem"]["group"][arm]["source_gap"]
            detail = "asserted" if metric == "unsupported" else "refusal"
            require(
                sum(x.get(detail, 0) for x in groups.values())
                == result[key]
                == sum(x[metric] for x in result["source_missing"].values()),
                key,
            )
        require(result["latency_n"] == result["valid"] <= result["all_timed"], "timed")
    fees = {line["batch"]: line for line in d["billing"]}
    require(len(fees) == len(d["billing"]) == 6, "distinct batches")
    require(fees["ivblind"]["calls"] == iv["formal_calls"], "project receipt count")
    require(fees["ragblind"]["calls"] == sum(x["n"] for x in readers.values()), "reader slots")
    for field in ("input", "output"):
        require(
            fees["ragblind"][field] == sum(x[field + "_tokens"] for x in readers.values()),
            "reader usage",
        )
    for row in fees.values():
        require(row["reserved_fen"] == 5 * row["calls"], "reservation")
        require(
            Decimal(str(row["estimated_cny"])) * 1_000_000 == 2 * row["input"] + 8 * row["output"],
            "cost",
        )
    require(sum(x["reserved_fen"] for x in fees.values()) <= 5000, "budget")

    # A narrowly scoped smoke uses the same five meanings on both screens.
    # Never pool these repetitions with the held-out interview families.
    require(set(d["public_smoke"]) == {"initial", "patch"}, "release phases")
    for run in d["public_smoke"].values():
        require(
            run["runs"] == run["one_step"] == run["success"] == 10
            and run["revoked_run_reads"] == run["runs"]
            and run["subjects"] == run["disabled"] == 2
            and run["tools"] == run["replay_charges"] == 0
            and run["replays"] == 2,
            "online accounting",
        )
        screens = run["semantic_counts"]
        require(
            set(screens) == {"desktop", "mobile_viewport"}
            and all(type(x) is int and 0 <= x <= 5 for x in screens.values()),
            "semantic checks by viewport",
        )
    require(not sum(d["public_smoke"]["initial"]["semantic_counts"].values()), "incident")
    targeted = d["gap_smoke"]
    require(
        targeted["subjects"] == targeted["disabled"] == 2
        and targeted["runs"] == targeted["one_step"] == targeted["success"] == 4
        and targeted["revoked_run_reads"] == targeted["runs"]
        and targeted["tools"] == targeted["replay_charges"] == 0
        and targeted["replays"] == 2
        and targeted["cross_history_404"] == targeted["cross_receipt_404"] == 4,
        "targeted delivery and isolation",
    )
    require(
        targeted["observed_discrepancy"] + targeted["missing_evidence"]
        == targeted["desktop"] + targeted["mobile_viewport"]
        == targeted["semantic_passed"]
        == 4,
        "targeted semantic checks",
    )
    qa = d["narrative"]
    require(all(row["n"] == 16 for row in qa.values()), "narrative sample sizes")
    free, limits = qa["free_form"], qa["thresholds"]
    require(free["both_present"] <= free["values2"] <= free["entered2"] <= 16, "targets")
    require(
        limits["strict_matches"]
        <= limits["matches"]
        <= limits["both"]
        <= limits["directions2"]
        <= limits["numbers2"]
        <= limits["bound2"]
        <= 16
        and limits["matches"] + limits["wrong"] + limits["rejected"] == limits["both"],
        "threshold diagnostic",
    )
    print({k: sum(row[k] for row in fees.values()) for k in ("calls", "unknown", "reserved_fen")})


if __name__ == "__main__":
    check(json.loads(Path(__file__).with_name("results.json").read_text(encoding="utf8")))
