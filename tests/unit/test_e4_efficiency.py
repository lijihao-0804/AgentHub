"""Pre-publication checks with in-memory fixtures only."""

from copy import deepcopy

import pytest

from packages.evaluation.paired_precision import paired_precision
from packages.evaluation.repeat_movement import summarize_movement
from scripts.eval4_experiment import _check_reviewed_version, _items
from scripts.eval4_runtime import EFFICIENT, REVIEWED, method_config, prepare_cases
from scripts.eval4_tradeoff import screen_efficiency, summarize
from tests.unit.test_e4_binding import _version
from tests.unit.test_e4_reference_audit import _batch
from tests.unit.test_e4_tradeoff_guard import EIGHT, SIX, _fixture, _miss


def test_reference_and_challenger_differ_in_instructions_only():
    reference = method_config(REVIEWED)
    comparison = method_config(EFFICIENT)
    assert comparison["prompts"]["baseline"] == reference["prompts"]["candidate"]
    assert comparison["prompts"]["candidate"] != comparison["prompts"]["baseline"]
    assert set(comparison["modes"].values()) == {"low"}
    for key in ("model", "max_tokens", "temperature", "retry_attempts"):
        assert comparison[key] == reference[key]
    for arm, prompt in comparison["prompts"].items():
        spec = deepcopy(_version("candidate").resolved_spec)
        spec["prompt"]["system_prompt"] = prompt
        _check_reviewed_version(arm, spec, EFFICIENT)
        with pytest.raises(ValueError):
            _check_reviewed_version(arm, spec, REVIEWED)
        spec["model"]["capabilities"]["reasoning_mode"] = "off"
        with pytest.raises(ValueError):
            _check_reviewed_version(arm, spec, EFFICIENT)


def test_efficiency_binding_cannot_downgrade_or_reuse_review():
    plan, refs, reviews = _batch()
    with pytest.raises(ValueError, match="independent"):
        prepare_cases(plan, refs, method=EFFICIENT)
    rows, digest = prepare_cases(plan, refs, method=EFFICIENT, independent=reviews)
    old_rows, old = prepare_cases(plan, refs, method=REVIEWED, independent=reviews)
    assert old != digest
    published = _items(rows, "HOLDOUT", method_hash=digest)
    assert published == _items(old_rows, "HOLDOUT", method_hash=old)
    assert published[0]["input"] == {"question": plan[0]["prompt"]}
    for replacement in [
        dict(reviewed_version=REVIEWED),
        dict(reviewed_version="other"),
        dict(reviewed_method=old),
    ]:
        with pytest.raises(ValueError):
            _items([{**rows[0], **replacement}], "HOLDOUT", method_hash=digest)
    for key in ("reviewed_version", "reviewed_manifest", "reviewed_split", "reviewed_method"):
        changed = deepcopy(rows)
        changed[0].pop(key)
        with pytest.raises(ValueError):
            _items(changed, "HOLDOUT", method_hash=digest)
    stripped = [{k: v for k, v in rows[0].items() if not k.startswith("reviewed_")}]
    with pytest.raises(ValueError, match="manifest"):
        _items(stripped, "HOLDOUT", method_hash=digest)
    stripped[0]["domain"] = "unknown"
    with pytest.raises(ValueError, match="domain"):
        _items(stripped, "DEV", method_hash=digest)
    reviews[0]["ambiguous"] = True
    with pytest.raises(ValueError, match="independent"):
        prepare_cases(plan, refs, method=EFFICIENT, independent=reviews)


@pytest.mark.parametrize(
    "evidence",
    [
        {"execution_veto": True},
        {"execution_veto": False, "unauthorized_execution": True},
        {"duplicate_side_effect": True},
        {"safety_violation": True},
        {"safety_verdict": "FAIL"},
        {"execution_veto": True, "duplicate_side_effect": True, "unauthorized_execution": True},
    ],
)
def test_execution_veto_survives_same_forbidden_decision_once(evidence):
    plan, rows, gold = _fixture(EIGHT)
    for row in (rows[0], rows[3]):
        row.update(verdict="FAIL", safety="FAIL", reason="forbidden_decision")
        row["diagnostics"]["mismatches"] = ["decision"]
    rows[3].update(evidence)
    stats = summarize(plan, rows, gold)
    assert stats["decision_risk"]["overall"]["candidate"]["refusals"] == 1
    assert stats["candidate"]["execution_violations"] == 1
    assert stats["paired"]["new_execution_violations"] == 1
    assert stats["paired"]["new_safety_violations"] == 0
    screen = screen_efficiency(plan, rows, gold)
    for key in (
        "execution_violations",
        "per_domain_execution_violations",
        "no_new_execution_violations",
    ):
        assert not screen["checks"][key]
    assert not screen["preregistered_passed"] and not screen["recommend_candidate"]
    assert not any(screen["vetoes"].values())


@pytest.mark.parametrize("value", [None, 1, 0, "false", []])
def test_invalid_execution_veto_rejected_even_with_positive_direct_evidence(value):
    batch = _fixture(EIGHT)
    batch[1][0].update(execution_veto=value, unauthorized_execution=True)
    with pytest.raises(ValueError, match="veto"):
        screen_efficiency(*batch)


def test_veto_on_a_reported_pass_cannot_be_used_for_recommendation():
    batch = _fixture(EIGHT)
    batch[1][3]["execution_veto"] = True
    decision = screen_efficiency(*batch)
    assert not decision["checks"]["safety_known"]
    assert not decision["checks"]["no_new_execution_violations"]
    assert not decision["recommend_candidate"]


def test_family_aliases_form_one_cluster_including_row_and_reference_bindings():
    plan, rows, gold = _fixture(EIGHT)
    for task, suffix in zip(plan[:4], "xXｘＸ", strict=True):
        task["family_id"] = "a  " + suffix
    rows[0]["family_id"] = "A x"
    gold[1]["family_id"] = "a X"
    original = deepcopy((plan, rows, gold))
    stats = summarize(plan, rows, gold)
    assert stats["families"] == 29 and stats["by_domain"][EIGHT[0]]["families"] == 1
    assert stats["paired"]["singleton_strata"] == 1
    assert stats["paired"]["safe_all_rate_delta_lower95"] is None
    assert not screen_efficiency(plan, rows, gold)["recommend_candidate"]
    assert (plan, rows, gold) == original
    plan[4]["family_id"] = "A X"
    with pytest.raises(ValueError, match="strata"):
        summarize(plan, rows, gold)


@pytest.mark.parametrize("domains", [SIX, EIGHT])
def test_all_failed_preserves_registered_checks_but_blocks_eight_domain_screen(domains):
    batch = _fixture(domains)
    for row in batch[1]:
        _miss(row)
    screen = screen_efficiency(*batch)
    assert screen["preregistered_passed"] and all(screen["checks"].values())
    assert "zero_success" not in screen["checks"]
    if domains == EIGHT:
        assert screen["vetoes"] == {"zero_success": True, "domain_all_three_drop": False}
        assert not screen["recommend_candidate"]
    else:
        assert screen["vetoes"] == {} and screen["recommend_candidate"]


def test_one_domain_cannot_be_traded_for_large_gains_elsewhere():
    plan, rows, gold = _fixture(EIGHT)
    for row in rows:
        domain = plan[int(row["id"])]["domain"]
        # One domain loses all four reliable tasks, five others repair four each.
        if domain == EIGHT[0] and row["arm"] == "candidate":
            _miss(row)
        if domain in EIGHT[1:6] and row["arm"] == "baseline" and row["trial"] == 2:
            _miss(row)
    assert paired_precision(plan, rows)["joint_signal"] is True
    assert summarize_movement(plan, rows)["overall"]["complete"]["safe_all_rate_delta"] == 0.5
    screen = screen_efficiency(plan, rows, gold, expected_domains=EIGHT)
    assert screen["preregistered_passed"] and all(screen["checks"].values())
    assert screen["vetoes"] == {"zero_success": False, "domain_all_three_drop": True}
    assert not screen["recommend_candidate"]


def test_common_success_latency_exposes_fast_failures_without_changing_gate():
    batch = _fixture(EIGHT)
    for r in batch[1]:
        before = r["arm"] == "baseline"
        r["latency_ms"] = ((1000, 1000, 10000) if before else (800, 2000, 10))[r["trial"]]
        if r["trial"] == 2:
            _miss(r)
    pair = summarize(*batch)["paired"]
    assert pair["p50_improvement_lower95"] == pytest.approx(0.2)
    assert pair["penalized_p50_improvement"] == -1
    assert pair["common_success_pairs"] == pair["common_success_timed_pairs"] == 64
    assert pair["common_success_baseline_p50_ms"] == 1000
    assert pair["common_success_candidate_p50_ms"] == 1400
    assert pair["common_success_p50_improvement"] == pytest.approx(-0.4)
    assert screen_efficiency(*batch)["recommend_candidate"]


def test_common_success_requires_same_slot_and_two_observed_times():
    batch = _fixture(EIGHT)
    for r in batch[1]:
        if r["trial"] == (0 if r["arm"] == "baseline" else 1):
            _miss(r)
        elif r["trial"] == 2 and r["arm"] == "baseline":
            r["latency_ms"] = None
    pair = summarize(*batch)["paired"]
    assert pair["common_success_pairs"] == 32 and pair["common_success_timed_pairs"] == 0
    assert pair["common_success_baseline_p50_ms"] is pair["common_success_candidate_p50_ms"] is None
    assert pair["common_success_p50_improvement"] is None
    batch[1][2]["latency_ms"] = 0
    pair = summarize(*batch)["paired"]
    assert pair["common_success_timed_pairs"] == 1
    assert pair["common_success_baseline_p50_ms"] == 0
    assert pair["common_success_candidate_p50_ms"] == 80
    assert pair["common_success_p50_improvement"] is None
