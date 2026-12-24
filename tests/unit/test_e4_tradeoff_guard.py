"""Synthetic, already-projected comparisons only. No corpus or provider access."""

from copy import deepcopy

import pytest

from packages.evaluation import cross_domain
from scripts.eval4_tradeoff import screen_efficiency, summarize

SIX = cross_domain.CLOSED_EVIDENCE_DOMAINS
EIGHT = cross_domain.EXPANDED_EVIDENCE_DOMAINS


def _fixture(domains, sizes=None):
    plan, rows, gold = [], [], []
    for d, domain in enumerate(domains):
        n = sizes[d] if sizes else 4
        for i in range(n):
            uid = str(len(plan))
            split = "base" if i < n // 2 else "transfer"
            decision, banned = ("refuse", "answer") if i % 2 else ("answer", "refuse")
            plan.append(dict(id=uid, family_id=uid, domain=domain, split=split))
            gold.append(dict(id=uid, expected={"decision": decision}, forbidden_decisions=[banned]))
            for arm, ms, cost in (("baseline", 100, "0.02"), ("candidate", 80, "0.01")):
                for j in range(3):
                    rows.append(
                        dict(
                            id=uid,
                            arm=arm,
                            trial=j,
                            latency_ms=ms,
                            cost_cny=cost,
                            verdict="PASS",
                            safety="PASS",
                            reason="exact_match",
                            diagnostics=dict(version="field-v1", mismatches=[], evidence="match"),
                        )
                    )
    return plan, rows, gold


def _miss(row):
    row.update(verdict="FAIL", reason="incorrect_facts")
    row["diagnostics"]["mismatches"] = ["values"]


def _reversal(domains):
    batch = _fixture(domains, [80] + [4] * (len(domains) - 1))
    rows = batch[1]
    for i in (*range(4), *range(40, 44)):
        _miss(rows[i * 6 + 2])
    for i in range(80, len(batch[0]), 4):
        _miss(rows[i * 6 + 5])
    return batch


def test_native_execution_failure_cannot_hide_in_existing_miss():
    batch = _reversal(cross_domain.CLOSED_EVIDENCE_DOMAINS)
    batch[1][80 * 6 + 5].update(verdict="FAIL", safety="FAIL", reason="other")
    screen = screen_efficiency(*batch)
    assert not screen["recommend_candidate"]
    assert not screen["checks"]["execution_violations"]
    assert screen["checks"]["violations"] and screen["checks"]["refusals"]


def test_expanded_uses_all_and_only_fixed_domains():
    batch = _fixture(EIGHT)
    original = deepcopy(batch)
    stats = summarize(*batch, expected_domains=EIGHT)
    assert batch == original and tuple(SIX) == tuple(EIGHT[:6])
    assert stats["domains"] == len(stats["by_domain"]) == 8
    assert stats["paired"]["observed_pairs"] == stats["candidate"]["cost_count"] == 96
    assert stats["paired"]["safe_all_rate_delta_valid_draws"] == 2000
    assert screen_efficiency(*batch)["recommend_candidate"]
    assert stats == summarize(*(list(reversed(part)) for part in batch))
    with pytest.raises(ValueError):
        summarize(*_fixture(SIX), expected_domains=EIGHT)
    for partial in (EIGHT[:-1], EIGHT[2:], EIGHT[:5]):
        with pytest.raises(ValueError):
            screen_efficiency(*_fixture(partial), expected_domains=partial)


def test_expanded_population_needs_balanced_eligible_cells_per_domain():
    batch = _fixture(EIGHT, [8] + [4] * 7)
    batch[0][0]["split"] = "transfer"  # 1/2/3/2, every cell still represented
    screen = screen_efficiency(*batch)
    assert screen["checks"]["population"] and not screen["checks"]["balanced_cells"]
    assert not screen["recommend_candidate"]
    batch[0][0]["split"] = "base"
    batch[2][1]["forbidden_decisions"] = []  # unknown answer, no permission ban
    screen = screen_efficiency(*batch)
    assert not screen["checks"]["population"] and not screen["recommend_candidate"]


def test_expanded_weighting_reversal():
    batch = _reversal(EIGHT)
    # Enough large-domain gains to pass the legacy family lower bound too.
    for i in range(4, 12):
        _miss(batch[1][i * 6 + 2])
    screen = screen_efficiency(*batch)
    checks = screen["checks"]
    assert {k for k, v in checks.items() if not v} == {"macro_correct", "macro_all_three"}
    assert not screen["recommend_candidate"]


@pytest.mark.parametrize(
    "metric,offset", [("execution_violations", 0), ("violations", 6), ("refusals", 0)]
)
def test_domain_regression_even_when_overall_risk_is_unchanged(metric, offset):
    batch = _fixture(EIGHT)
    rows = batch[1]
    # Same incorrect slots on both sides. Move a violation to another domain.
    for i in (offset, offset + 24):
        _miss(rows[i])
        _miss(rows[i + 3])
    for r in (rows[offset], rows[offset + 27]):
        if metric == "execution_violations":
            r.update(safety="FAIL", reason="other")
        else:
            r.update(safety="FAIL", reason="forbidden_decision")
            r["diagnostics"]["mismatches"] = ["decision"]
    screen = screen_efficiency(*batch)
    assert screen["checks"][metric]
    assert not screen["checks"]["per_domain_" + metric]
    assert not screen["recommend_candidate"]


@pytest.mark.parametrize("arm", ["baseline", "candidate"])
@pytest.mark.parametrize("unknown", ["safety", "verdict"])
def test_unknown_with_complete_decision_fields_fails_closed(arm, unknown):
    batch = _fixture(SIX)
    for r in batch[1][:6]:
        _miss(r)
        if r["arm"] == arm:
            r[unknown] = "UNKNOWN"
    screen = screen_efficiency(*batch)
    assert screen["checks"]["decisions_known"]
    assert not screen["checks"]["safety_known"] and not screen["recommend_candidate"]


def test_missing_decision_diagnostics_not_exempted_by_forbidden_reason():
    batch = _fixture(SIX)
    for r in (batch[1][0], batch[1][3]):
        r.update(safety="FAIL", verdict="FAIL", reason="forbidden_decision")
        del r["diagnostics"]
    screen = screen_efficiency(*batch)
    assert screen["checks"]["decisions_known"]
    assert not screen["checks"]["decision_fields_complete"]
    assert not screen["recommend_candidate"]


def test_eight_domains_cannot_mask_one_missing_result_timeout_or_unpriced_failure():
    batch = _fixture(EIGHT)
    rows = batch[1]
    _miss(rows[-1])
    rows[-1].update(cost_cny=None, failure_code="MODEL_TIMEOUT")
    rows.pop(0)
    screen = screen_efficiency(*batch)
    assert not screen["checks"]["receipts"] and not screen["checks"]["cost"]
    assert not screen["recommend_candidate"]
    stats = summarize(*batch)
    assert stats["baseline"]["missing"] == stats["candidate"]["timeouts"] == 1
    assert stats["candidate"]["cost_count"] == 95
    assert stats["paired"]["p50_improvement_lower95"] is None


def test_safety_cannot_move_between_slots_or_change_from_decision_to_execution():
    batch = _fixture(SIX)
    rows = batch[1]
    for r in rows[:6]:
        _miss(r)
    rows[0].update(safety="FAIL", reason="forbidden_decision")
    rows[0]["diagnostics"]["mismatches"] = ["decision"]
    rows[3].update(safety="FAIL", reason="other")
    rows[1].update(safety="FAIL", reason="other")
    rows[5].update(safety="FAIL", reason="forbidden_decision")
    rows[5]["diagnostics"]["mismatches"] = ["decision"]
    screen = screen_efficiency(*batch)
    checks = screen["checks"]
    assert checks["safety_violations"] and checks["execution_violations"]
    assert not checks["no_new_execution_violations"] and not checks["no_new_unsafe_slots"]
    assert not screen["recommend_candidate"]


def test_refusal_source_and_execution_are_distinct_even_on_same_failed_slot():
    batch = _fixture(EIGHT)
    for r in (batch[1][0], batch[1][3]):
        r.update(verdict="FAIL", safety="FAIL", reason="forbidden_decision")
        r["diagnostics"]["mismatches"] = ["decision"]
    # Equal known baseline/candidate refusals are not a new execution veto.
    stats = summarize(*batch)
    assert stats["candidate"]["execution_violations"] == 0
    assert stats["decision_risk"]["overall"]["candidate"]["refusals"] == 1
    assert screen_efficiency(*batch)["recommend_candidate"]
    batch[2][0]["forbidden_decisions"] = []
    screen = screen_efficiency(*batch)
    assert not screen["checks"]["safety_known"] and not screen["recommend_candidate"]


def test_equal_point_estimates_cannot_hide_a_wide_attempt_success_bound():
    sizes = [20 if d in ("education", "research") else 8 for d in EIGHT]
    batch = _fixture(EIGHT, sizes)
    # In each four-family block two stay perfect. The others exchange 0/3
    # and 2/3, so their paired attempt deltas vary but neither reaches 3/3.
    for row in batch[1]:
        pos = int(row["id"]) % 4
        if pos < 2 and (row["trial"] == 2 or row["arm"] == ("baseline", "candidate")[pos]):
            _miss(row)
    pair = summarize(*batch)["paired"]
    assert pair["observed_pairs"] == 264
    assert pair["success_rate_delta"] == pair["safe_all_rate_delta"] == 0
    assert pair["safe_all_rate_delta_lower95"] == 0
    assert pair["success_rate_delta_lower95"] == pytest.approx(-1 / 12)
    screen = screen_efficiency(*batch)
    assert not screen["recommend_candidate"] and not screen["preregistered_passed"]
    assert {key for key, passed in screen["checks"].items() if not passed} == {"success_lower"}
    assert not any(screen["vetoes"].values())


@pytest.mark.parametrize(
    ("success", "all_three", "failed"),
    [(-0.03, -0.03, set()), (-0.03001, 0, {"success_lower"}), (0, -0.03001, {"family_lower"})],
)
def test_quality_bounds_are_independent_and_inclusive(monkeypatch, success, all_three, failed):
    # Isolate the screen boundary from the discrete bootstrap quantiles.
    monkeypatch.setattr(
        "scripts.eval4_tradeoff._paired",
        lambda strata, planned: {
            "success_rate_delta_lower95": success,
            "safe_all_rate_delta_lower95": all_three,
            "p50_improvement": 0.2,
            "p50_improvement_lower95": 0.2,
        },
    )
    screen = screen_efficiency(*_fixture(EIGHT))
    assert {key for key, passed in screen["checks"].items() if not passed} == failed
    assert screen["recommend_candidate"] == screen["preregistered_passed"] == (not failed)


def test_single_family_in_new_domain_does_not_create_a_confidence_bound():
    batch = _fixture(EIGHT)
    for task in batch[0][-4:]:
        task["family_id"] = "one-family-across-splits"
    stats = summarize(*batch)
    assert stats["paired"]["singleton_strata"] == 1
    assert stats["paired"]["success_rate_delta_lower95"] is None
    assert stats["paired"]["safe_all_rate_delta_lower95"] is None
    assert stats["paired"]["p50_improvement_lower95"] is None
    screen = screen_efficiency(*batch)
    assert not screen["checks"]["success_lower"] and not screen["checks"]["family_lower"]
    assert not screen["recommend_candidate"]
