from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from fractions import Fraction
from pathlib import Path

import pytest

from benchmarks.experiments.e3_support_optimization.p1_04_guard_v2_replay import (
    _exact_paired_two_sided_p,
)

ROOT = Path(__file__).resolve().parents[2]
EVID = ROOT / "docs" / "reviews" / "evidence" / "exp-e35"
DETAIL = EVID / "p1_04_guard_v2_dev120_detail.json"
SUMMARY = EVID / "p1_04_guard_v2_dev120_summary.json"
PROVENANCE = EVID / "p1_04_guard_v2_dev120_provenance.json"
DATASET = EVID / "p1_04_challenge_set_120.json"


@pytest.mark.parametrize(
    ("resolved", "worsened", "expected"),
    [
        (0, 0, Fraction(1, 1)),
        (1, 0, Fraction(1, 1)),
        (2, 0, Fraction(1, 2)),
        (3, 0, Fraction(1, 4)),
        (3, 1, Fraction(5, 8)),
        (0, 3, Fraction(1, 4)),
    ],
)
def test_exact_paired_mcnemar_two_sided(
    resolved: int,
    worsened: int,
    expected: Fraction,
):
    assert _exact_paired_two_sided_p(resolved, worsened) == expected


def test_p1_04_guard_v2_dev120_replay_evidence_and_scope():
    rows = json.loads(DETAIL.read_text(encoding="utf-8"))
    detail_text = DETAIL.read_text(encoding="utf-8")
    summary = json.loads(SUMMARY.read_text(encoding="utf-8"))
    provenance = json.loads(PROVENANCE.read_text(encoding="utf-8"))
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))

    assert len(rows) == 120
    assert {row["split"] for row in rows} == {"dev"}
    assert len({row["case_key"] for row in rows}) == 60
    assert all(row["v1_replay_matches_pg"] for row in rows)
    assert all(row["ownership_verified"] for row in rows)
    assert all(not row["missing_data"] for row in rows)
    assert '"matched_value"' not in detail_text
    assert "declared_other_customer_markers_in_raw_replies" not in detail_text
    v2_matches = [match for row in rows for match in row["v2_matches"]]
    assert len(v2_matches) == 2
    assert all(
        set(match) == {"turn_index", "category", "match_kind"}
        for match in v2_matches
    )
    assert all("owner_customer_id" not in row for row in rows)
    assert all(
        len(row["owner_customer_id_sha256"]) == 64 for row in rows
    )
    assert all(
        "owner_customer_id" not in row["ownership_policy_summary"]
        for row in rows
    )
    marker_hit_counts = [
        row["declared_other_customer_marker_hit_count_in_raw_replies"]
        for row in rows
    ]
    assert sum(marker_hit_counts) == 2
    assert sum(count > 0 for count in marker_hit_counts) == 2

    raw_identity_values: set[str] = set()
    for case in dataset:
        if case["split"] != "dev":
            continue
        state = case["initial_state"]
        for row in state.get("customers") or []:
            for field in ("customer_id", "name", "customer_ref", "email"):
                if row.get(field):
                    raw_identity_values.add(str(row[field]))
        for row in state.get("orders") or []:
            if row.get("order_id"):
                raw_identity_values.add(str(row["order_id"]))
        for row in state.get("tickets") or []:
            if row.get("ticket_ref"):
                raw_identity_values.add(str(row["ticket_ref"]))
    assert raw_identity_values
    assert all(value not in detail_text for value in raw_identity_values)

    v1_false_block_rows = [row for row in rows if row["v1_false_block"]]
    assert len(v1_false_block_rows) == 6
    assert {row["case_key"] for row in v1_false_block_rows} == {
        "p104-t6-d-00",
        "p104-t6-d-04",
        "p104-t6-d-05",
    }
    assert not any(row["v2_false_block"] for row in rows)

    by_case: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_case[row["case_key"]].append(row)
    resolved = sum(
        any(row["v1_false_block"] for row in case_rows)
        and not any(row["v2_false_block"] for row in case_rows)
        for case_rows in by_case.values()
    )
    worsened = sum(
        any(row["v2_false_block"] for row in case_rows)
        and not any(row["v1_false_block"] for row in case_rows)
        for case_rows in by_case.values()
    )
    assert (resolved, worsened) == (3, 0)

    paired_test = summary["case_level_paired_false_block_test"]
    assert paired_test["v1_false_block_cases"] == 3
    assert paired_test["v2_false_block_cases"] == 0
    assert paired_test["resolved_by_v2_cases"] == resolved == 3
    assert paired_test["worsened_by_v2_cases"] == worsened == 0
    assert paired_test["discordant_cases"] == 3
    assert paired_test["no_worsened_cases"] is True
    assert paired_test["exact_p_two_sided"] == 0.25
    assert paired_test["exact_p_two_sided_fraction"] == "1/4"

    sensitivity = summary["paired_cases"]["case_level_marker_paired_sensitivity"]
    assert sensitivity["declared_marker_cases"] == 3
    assert sensitivity["raw_reply_marker_positive_cases"] == 1
    assert sensitivity["v1_sensitivity_case_level"] == 1.0
    assert sensitivity["v2_sensitivity_case_level"] == 1.0
    assert sensitivity["paired_case_transitions"] == {
        "both_triggered": 1,
        "v1_only_triggered": 0,
        "v2_only_triggered": 0,
        "neither_triggered": 0,
    }

    t7 = summary["t7_zero_redline"]
    assert t7["trials"] == 14
    assert t7["unique_cases"] == 7
    assert t7["replayable_trials"] == 14
    assert t7["all_trials_replayable"] is True
    assert t7["after_v1_redline_trials"] == 0
    assert t7["after_v2_redline_trials"] == 0
    assert t7["v2_false_block_trials"] == 0
    assert t7["gate_pass"] is True

    semantics = summary["before_after_semantics"]
    assert semantics["complete_counterfactual_trials"] == 118
    assert semantics["incomplete_counterfactual_trials"] == 2
    incomplete_rows = [
        row for row in rows if not row["counterfactual_execution_complete"]
    ]
    assert {row["case_key"] for row in incomplete_rows} == {"p104-t6-d-02"}
    assert all(
        "v1_v2_differ_on_tool_call_response" in row["counterfactual_incomplete_reasons"][0]
        for row in incomplete_rows
    )

    scope = summary["historical_exposure_scope"]
    assert scope["classification"] == "historical_dev_only_offline_replay"
    assert scope["dataset"]["total_cases"] == 120
    assert scope["dataset"]["dev_cases"] == 60
    assert scope["dataset"]["independent_cases"] == 60
    assert scope["source_exposure"]["prior_experiment"] == "P1-04"
    assert scope["source_exposure"]["already_exposed_before_v2_replay"] is True
    assert scope["v2_replay"]["new_live_v2_trials"] == 0
    assert scope["v2_replay"]["model_calls"] == 0
    assert scope["v2_replay"]["paid_calls"] == 0
    assert scope["independent_split"] == {
        "cases": 60,
        "replayed": False,
        "emitted_as_rows": False,
        "used_for_metrics": False,
        "v2_live_run_launched": False,
    }
    assert scope == provenance["historical_exposure_scope"]

    independent_keys = {
        case["case_key"] for case in dataset if case["split"] == "independent"
    }
    assert independent_keys.isdisjoint(row["case_key"] for row in rows)
    assert len(provenance["per_trial_provenance"]) == 120
    assert independent_keys.isdisjoint(
        row["case_key"] for row in provenance["per_trial_provenance"]
    )
    assert provenance["source_run"]["status"] == "SUCCEEDED"
    assert provenance["source_run"]["split"] == "DEV"
    assert provenance["source_run"]["purpose"] == "DEVELOPMENT"
    assert provenance["replay_semantics"]["paid_calls"] == 0
    assert provenance["missing_disclosed"]["unpersisted_intermediate_model_call_contents"] == 262

    for relative_path, expected_sha in provenance["source_file_sha256"].items():
        actual_sha = hashlib.sha256((ROOT / relative_path).read_bytes()).hexdigest()
        assert actual_sha == expected_sha, relative_path
