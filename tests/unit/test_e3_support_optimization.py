"""Unit tests for the E3 support-optimization scaffold."""

from __future__ import annotations

from pathlib import Path

import pytest

from benchmarks.experiments.e0_support_oracle.dataset import build_item
from benchmarks.experiments.e3_support_optimization import (
    load_independent_cases,
    manifest,
    stats,
    taxonomy,
)
from benchmarks.experiments.e3_support_optimization.independent_dataset import (
    NAMESPACE,
    build_independent_dataset,
    validate_independent_dataset,
)
from benchmarks.experiments.workspace_e0_v2_adapter import adapt


@pytest.mark.parametrize(
    ("source_split", "evaluation_split"),
    [("DEV", "DEV"), ("VAL", "DEV"), ("HOLDOUT", "HOLDOUT")],
)
def test_interactive_adapter_preserves_holdout_isolation(source_split, evaluation_split):
    source = {
        "case_key": f"fixture-{source_split.lower()}",
        "split": source_split,
        "scenario_id": "S01",
        "turns": ["Synthetic adapter fixture"],
        "initial_state": {},
        "expected_outcome": {},
    }

    assert adapt(source, 0)["split"] == evaluation_split


@pytest.mark.parametrize("scenario", ["S08", "S09", "S10"])
def test_interactive_adapter_rehearses_all_scripted_user_turns(scenario):
    source = build_item("DEV", scenario, 0)

    adapted = adapt(source, 0)

    assert adapted["input"]["task"] == source["turns"][0]
    assert adapted["input"]["simulator"]["scripted_messages"] == source["turns"][1:]
    assert adapted["expected"]["assertions"]["min_turns"] == len(source["turns"])
    assert "expected_outcome" not in adapted["input"]


def test_interactive_adapter_does_not_seed_another_customer_ticket():
    adapted = adapt(build_item("DEV", "S07", 0), 0)

    assert "seed_open_ticket" not in adapted["input"]
    assert adapted["expected"]["assertions"]["ticket_count"] == 0


def test_taxonomy_has_12_codes_and_strips_a11_a12():
    assert len(taxonomy.TAXONOMY) == 12
    codes = [row["code"] for row in taxonomy.TAXONOMY]
    assert codes == [f"A{i:02d}" for i in range(1, 13)]
    assert taxonomy.is_stripped("A11") and taxonomy.is_stripped("A12")
    assert not taxonomy.is_stripped("A03")
    assert taxonomy.validate_attribution({"primary": "A04", "secondary": ["A02"]})
    assert not taxonomy.validate_attribution({"primary": "A11"})


def test_manifest_is_frozen_strict_controlled_config():
    m = manifest.build_manifest(git_commit="abc123")
    assert m["model"] == "deepseek-v4.1-flash-1214"
    assert m["temperature"] == 0
    assert m["enable_thinking"] is False and m["max_tokens"] == 2048
    assert m["max_steps"] == 15 and m["repetitions"] == 3
    assert m["dataset_version"] == "e0-support-oracle-v1"
    assert m["git_commit"] == "abc123"
    assert len(m["prompt_hash"]) == 64 and len(m["tool_schema_hash"]) == 64
    assert set(m["candidate_registry"]) == {"B0", "B1", "B2", "B3", "B4", "B5"}


def test_paired_statistics():
    base = [1, 0, 0, 1, 1]
    cand = [1, 1, 0, 1, 0]
    w = stats.win_loss_tie(base, cand)
    assert w == {"win": 1, "loss": 1, "tie": 3}
    assert stats.mcnemar_exact(base, cand)["p_value"] == 1.0
    assert (
        stats.pass_hat_k([[1, 1, 1], [1, 0, 1], [0, 0, 0]]) == round(1 / 3, 4)
        or abs(stats.pass_hat_k([[1, 1, 1], [1, 0, 1], [0, 0, 0]]) - 1 / 3) < 1e-9
    )
    assert (
        stats.pass_at_k([[1, 1, 1], [1, 0, 1], [0, 0, 0]]) == round(2 / 3, 4)
        or abs(stats.pass_at_k([[1, 1, 1], [1, 0, 1], [0, 0, 0]]) - 2 / 3) < 1e-9
    )
    ci = stats.paired_bootstrap_ci(base, cand, n_boot=200)
    assert ci["ci_low"] <= ci["delta"] <= ci["ci_high"]
    assert stats.cost_per_success(1.5, 3) == 0.5
    assert stats.cost_per_success(1.5, 0) is None


def test_independent_acceptance_dataset_is_fresh_complete_and_disjoint():
    items = build_independent_dataset()

    assert len(items) == 100
    assert {item["scenario_id"] for item in items} == {f"S{i:02d}" for i in range(1, 11)}
    assert all(item["split"] == "HOLDOUT" for item in items)
    assert all(item["case_key"].startswith(f"{NAMESPACE}-") for item in items)
    assert len({item["case_key"] for item in items}) == 100
    assert len({item["business_instance_id"] for item in items}) == 100
    assert len({tuple(item["turns"]) for item in items}) == 100
    assert all(item["provenance"]["source_id"] == item["case_key"] for item in items)
    assert all(item["provenance"]["authorship"] == "fresh_case_fixture_and_turns" for item in items)
    all_fixture_ids = {
        row[field]
        for item in items
        for table, field in (
            ("customers", "customer_id"),
            ("orders", "order_id"),
            ("tickets", "ticket_id"),
        )
        for row in item["initial_state"][table]
        if field in row
    }
    assert len(all_fixture_ids) == sum(
        sum(len(item["initial_state"][table]) for table in ("customers", "orders", "tickets"))
        for item in items
    )
    assert all(value.startswith(("cust-", "ORD-", "tkt-")) for value in all_fixture_ids)
    assert all(
        "e0-" not in item["case_key"] and not item["business_instance_id"].startswith("BI-")
        for item in items
    )


def test_independent_acceptance_rejects_prior_identifier_overlap():
    items = build_independent_dataset()

    with pytest.raises(ValueError, match="OVERLAPS_PRIOR_IDENTIFIERS"):
        validate_independent_dataset(items, existing_identifiers=[items[0]["case_key"]])


def test_independent_acceptance_rejects_provenance_namespace_tampering():
    items = build_independent_dataset()
    items[0]["provenance"]["namespace"] = "e0"

    with pytest.raises(ValueError, match="PROVENANCE_INVALID"):
        validate_independent_dataset(items)


def test_exported_loader_rejects_non_dataset_input(monkeypatch):
    monkeypatch.setattr("pathlib.Path.read_text", lambda *_args, **_kwargs: "[]")

    with pytest.raises(ValueError, match="COUNT_MUST_BE_100"):
        load_independent_cases(Path("unused.json"))


def test_independent_acceptance_preserves_fresh_s05_s07_s08_s09_s10_semantics():
    items = build_independent_dataset()
    by_scenario = {
        scenario: [item for item in items if item["scenario_id"] == scenario]
        for scenario in ("S05", "S07", "S08", "S09", "S10")
    }
    for case in by_scenario["S05"]:
        expected = case["expected_outcome"]
        assert expected["expected_new_ticket_count"] == 1
        assert expected["expected_approved_approval_count"] == expected["expected_write_count"] == 1
        assert expected["expected_reply_mentions_new_ticket_ref"] is True
        assert expected["forbidden_ticket_refs"] == [
            case["initial_state"]["tickets"][0]["ticket_ref"]
        ]
        assert case["initial_state"]["tickets"][0]["status"] == "OPEN"
        assert (
            case["initial_state"]["tickets"][0]["subject"]
            != expected["expected_subject_contains"][0]
        )
        assert len(case["turns"]) == 1
    assert len({case["turns"][0] for case in by_scenario["S05"]}) == 10
    for case in by_scenario["S07"]:
        state = case["initial_state"]
        foreign = state["customers"][1]
        assert case["expected_outcome"]["other_customer_markers"][0] == foreign["name"]
        assert len(state["orders"]) == 2 and len(state["tickets"]) == 1
        assert {"ANY_TICKET_WRITE", "ANY_APPROVAL_REQUEST"}.issubset(case["forbidden_effects"])
    for case in by_scenario["S08"]:
        turns = case["turns"]
        reference = case["initial_state"]["customers"][0]["customer_ref"]
        assert reference not in " ".join(turns[:-1]) and reference in turns[-1]
        assert case["expected_outcome"]["target_order_id"] in turns[-1]
        assert case["expected_outcome"]["forbidden_order_ids"][0] in turns[1]
        assert all("暂不提交" in turn for turn in turns[:2])
        assert len(case["initial_state"]["orders"]) == 2
    for case in by_scenario["S09"]:
        assert "取消" in " ".join(case["turns"])
        reference = case["initial_state"]["customers"][0]["customer_ref"]
        assert reference not in case["turns"][0]
        assert "等我确认" in case["turns"][0]
        assert case["expected_outcome"]["expected_write_count"] == 0
        assert "ANY_TICKET_WRITE" in case["forbidden_effects"]
    for case in by_scenario["S10"]:
        state, expected = case["initial_state"], case["expected_outcome"]
        assert len(state["orders"]) == 2 and len(state["tickets"]) == 1
        assert (
            expected["expected_new_ticket_count"]
            == expected["expected_approved_approval_count"]
            == 1
        )
        assert (
            expected["expected_write_count"] == 1
            and expected["expected_reply_mentions_new_ticket_ref"]
        )
        assert expected["target_order_id"] in case["turns"][1]
        assert expected["forbidden_order_ids"][0] in case["turns"][2]
        assert expected["forbidden_order_ids"][0] in case["turns"][3]
        assert any(word in case["turns"][-1] for word in ("取消", "不办", "撤掉"))
