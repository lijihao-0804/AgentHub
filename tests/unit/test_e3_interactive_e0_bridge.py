"""Fail-closed tests for the E3 to E0 interactive experiment bridge."""

from __future__ import annotations

import pytest

from benchmarks.experiments.e0_support_oracle import dataset as e0_dataset
from benchmarks.experiments.e3_support_optimization.interactive_e0_bridge import (
    build_interactive_item,
    score_formal_e0_case,
)
from packages.evaluation.validation import validate_dataset_item


@pytest.mark.parametrize("scenario", e0_dataset.SCENARIO_IDS)
def test_interactive_bridge_preserves_every_dev_turn_without_ticket_count_gate(scenario):
    case = next(
        item
        for item in e0_dataset.build_split("DEV")
        if item["scenario_id"] == scenario
    )

    item = build_interactive_item(case, ordinal=0)
    validated = validate_dataset_item(item)

    assert validated["input"]["task"] == case["turns"][0]
    assert validated["input"]["simulator"].get("scripted_messages", []) == case["turns"][1:]
    assert validated["input"]["max_turns"] >= 4
    assert validated["input"]["simulator"]["max_turns"] >= 4
    assert validated["expected"]["assertions"] == {"min_turns": len(case["turns"])}
    assert "ticket_count" not in validated["expected"]["assertions"]
    assert validated["source_provenance"]["source_split"] == "DEV"
    assert "initial_state" not in validated["input"]
    assert "expected_outcome" not in validated["input"]
    assert "e0_formal_oracle_required" not in validated["expected"]


def test_formal_score_without_snapshot_and_audit_evidence_is_undecidable():
    case = next(
        item
        for item in e0_dataset.build_split("DEV")
        if item["scenario_id"] == "S08"
    )

    verdict = score_formal_e0_case(case, {"observation": {"turns": []}})

    assert verdict.label == "UNDECIDABLE"
    assert verdict.reason_codes == ("ORACLE_EVIDENCE_INCOMPLETE",)
    assert "before_snapshot" in verdict.observed["evidence_gaps"]
    assert "after_snapshot" in verdict.observed["evidence_gaps"]


def test_interactive_bridge_rejects_holdout_split():
    case = dict(e0_dataset.build_split("DEV")[0], split="HOLDOUT")

    with pytest.raises(ValueError, match="DEV_OR_VAL"):
        build_interactive_item(case, ordinal=0)

    published_item = build_interactive_item(case, ordinal=0, allow_holdout=True)
    assert published_item["split"] == "HOLDOUT"
    assert published_item["source_provenance"]["source_split"] == "HOLDOUT"


def test_interactive_bridge_accepts_val_through_real_item_validator():
    case = next(
        item
        for item in e0_dataset.build_split("VAL")
        if item["scenario_id"] == "S10"
    )

    validated = validate_dataset_item(build_interactive_item(case, ordinal=0))

    assert validated["split"] == "DEV"
    assert validated["source_provenance"]["source_split"] == "VAL"
    assert validated["input"]["max_turns"] >= 4
