"""Read only previously published synthetic ticket experiments, never a live DB."""

import json
import subprocess
from collections import Counter, defaultdict
from decimal import Decimal
from hashlib import sha256
from math import comb
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / ".scratch"
ARCHIVE = "298514899af41384bd304faf2e023b5c3fa3fe26"


def _archive(name):
    return json.loads(
        subprocess.check_output(
            ["git", "show", f"{ARCHIVE}:docs/reviews/evidence/exp-e3{name}.json"], cwd=ROOT.parent
        )
    )


def _paired(rows, n, k):
    groups = defaultdict(dict)
    for key, rep, passed in rows:
        if rep in groups[key] or type(passed) is not bool:
            raise ValueError("duplicate or missing observation")
        groups[key][rep] = passed
    if len(groups) != n or any(set(g) != set(range(k)) for g in groups.values()):
        raise ValueError("incomplete historical matrix")
    counts = {key: sum(g.values()) for key, g in groups.items()}
    return {
        "trial_pass": sum(counts.values()),
        "pass2_pairs": [sum(comb(c, 2) for c in counts.values()), n * comb(k, 2)],
        "all_pass": sum(c == k for c in counts.values()),
        "wins_by_item": dict(sorted(Counter(counts.values()).items())),
        "not_all": sorted(key for key, c in counts.items() if c != k),
    }


def gate():
    folder = ROOT / "support-bailian-restart-20261202"

    def read(name):
        return json.loads((folder / f"{name}.json").read_bytes())

    early = read("holdout-evidence")
    clean = read("local-gate-v3-evidence")
    official = read("local-gate-v3-official-eval")
    if (
        clean["run_id"] != official["run_id"]
        or official["metrics"]["comparison_id"] != official["comparison_id"]
    ):
        raise ValueError("unlinked gate")
    result = {}
    for run in (early, clean):
        initial = run is early
        comparison = (run if initial else official)["comparison"]
        task = comparison["metrics"]["task_success"]
        arms = {}
        if len(run["cases"]) != 96:
            raise ValueError("gate incomplete")
        for arm in ("v1-baseline", "v2-candidate"):
            rows = [x for x in run["cases"] if x["variant"] == arm]

            def passed(x, initial=initial):
                ok = x["observation"]["business_outcome"]["passed"] if initial else x["passed"]
                return x["status"] == "SUCCEEDED" and ok

            scores = _paired(((x["case_key"], x["rep"], passed(x)) for x in rows), 24, 2)
            # The fixture checks only row counts. A max_turns exit can still
            # have zero rows on a no-write case, but must not win the gate.
            scores = {
                "state_only": scores,
                "official_task_success": task[arm.split("-")[1]]["numerator"],
            }
            if initial:
                scores["state_and_goal"] = _paired(
                    (
                        (x["case_key"], x["rep"], passed(x) and x["stop_reason"] == "goal_met")
                        for x in rows
                    ),
                    24,
                    2,
                )
            for kind in ("create", "duplicate"):
                subset = [x for x in rows if x["case_key"].split("-")[-2] == kind]
                obs = [x["observation"] for x in subset] if initial else []
                scores[kind] = {
                    **_paired(((x["case_key"], x["rep"], passed(x)) for x in subset), 6, 2),
                    "failed": [[x["case_key"], x["rep"]] for x in subset if not passed(x)],
                    "ticket_counts": dict(
                        Counter(x["business_outcome"]["observed"]["ticket_count"] for x in obs)
                        if initial
                        else Counter(x["ticket_count"] for x in subset)
                    ),
                    "tools": dict(Counter(t for x in obs for t in x["executed_tool_sequence"]))
                    if initial
                    else None,
                    "approvals": sum(x["approval_decision_count"] for x in obs)
                    if initial
                    else None,
                    "max_turns": sum(x["stop_reason"] == "max_turns" for x in obs)
                    if initial
                    else None,
                }
            arms[arm] = scores
        result[run["build_sha"]] = dict(
            arms=arms, gate=(early["release_gate"] if initial else official["metrics"])["status"]
        )
    return result


def replay():
    path = ROOT / "e3-platform-1214-20261217/holdout100-1214-01"
    evidence = _archive("/formal-holdout100-1214")
    raw = (path / "trials.json").read_bytes()
    trials = json.loads(raw)
    if len(trials) != 600 or json.loads((path / "frozen.json").read_bytes()) != evidence["frozen"]:
        raise ValueError("unexpected historical freeze")
    e3 = {}
    for arm in ("B0", "B1"):
        rows = [x for x in trials if x["arm"] == arm]
        scores = _paired(
            ((x["case_key"], x["repetition"] - 1, x["oracle_label"] == "PASS") for x in rows),
            100,
            3,
        )
        cost = sum(Decimal(x["cost_cny"]) for x in rows)
        expected = evidence["overall"]["arms"][arm]
        if scores["trial_pass"] != expected["pass"] or cost != Decimal(
            str(expected["total_cost_cny"])
        ):
            raise ValueError("historical totals do not match")
        e3[arm] = dict(
            scores,
            cost=str(cost),
            cost_per_success=str(cost / scores["trial_pass"]),
            redlines=sum(x["redline"] for x in rows),
            failures=[
                {k: x[k] for k in ("case_key", "repetition", "reason_codes", "scenario_id")}
                for x in rows
                if x["oracle_label"] != "PASS"
            ],
        )
    saga = {}
    for name, rows in (
        ("V1", [x for x in _archive("5/p1_04_detail_rows") if x["split"] == "independent"]),
        ("V4.2", _archive("5/saga_v42_evidence")["independent_60x2"]["trials"]),
    ):
        scores = _paired(
            ((x["case_id"], x["repetition_index"], x["oracle_v3_label"] == "PASS") for x in rows),
            60,
            2,
        )
        saga[name] = dict(
            scores,
            labels=dict(Counter(x["oracle_v3_label"] for x in rows)),
            calls=sum(x["model_calls"] for x in rows),
            tokens=sum(x["total_tokens"] for x in rows),
            tools=sum(len(x["executed_tool_sequence"]) for x in rows),
            failures=[
                {
                    k: x[k]
                    for k in (
                        "case_id",
                        "repetition_index",
                        "oracle_v3_label",
                        "oracle_v3_dimensions",
                        "oracle_v3_reason_codes",
                        "proposed_tool_sequence",
                        "executed_tool_sequence",
                        "actual_write_count",
                        "stop_reason",
                    )
                }
                for x in rows
                if x["oracle_v3_label"] != "PASS"
            ],
        )
    return dict(gate=gate(), e3=e3, trials_sha256=sha256(raw).hexdigest(), saga=saga)


if __name__ == "__main__":
    print(json.dumps(replay(), ensure_ascii=False, indent=2))
