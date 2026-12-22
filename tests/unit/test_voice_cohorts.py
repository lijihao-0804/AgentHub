"""Synthetic online evidence only. No benchmark grades or transcript content."""

import json
from uuid import UUID

import pytest

from packages.evaluation.voice_cohorts import build_cohorts

_VERSION = str(UUID(int=1))
_PROFILE = "a" * 64


def turn(status="SUCCEEDED", *, sound=100, server=80, cost=0.02, complete=True):
    return {
        "agent_version_id": _VERSION,
        "profile_hash": _PROFILE,
        "status": status,
        "metrics": {
            "first_sound_ms": sound,
            "server_audio_ms": server,
            "usage_complete": complete,
        },
        "estimated_cny": cost,
    }


def cohort(rows):
    (result,) = build_cohorts(rows)
    return result


def test_success_only_latency_interpolates_and_cost_covers_every_turn():
    rows = [turn(sound=i, server=i / 2) for i in (0, 10, 20, 30, 40)]
    rows += [turn("FAILED", cost=0.11), turn("CANCELLED", cost=0)]
    rows[0]["metrics"]["private"] = "unrelated"
    rows[0]["turn_id"] = "unrelated"
    assert cohort(rows) == {
        "agent_version_id": _VERSION,
        "profile_hash": _PROFILE,
        "total": 7,
        "success": 5,
        "first_n": 5,
        "first_p50_ms": 20,
        "first_p95_ms": 38,
        "server_p50_ms": 10,
        "failure_rate": 1 / 6,
        "mean_cost_cny": pytest.approx(0.03),
        "gate": "review",
        "reasons": ["failure"],
    }


def test_version_profile_pairs_in_first_seen_order_keep_older_matches():
    rows = [turn(), dict(turn(sound=543), agent_version_id=str(UUID(int=2)))]
    rows.extend(dict(turn(), profile_hash=f"{i:064x}") for i in range(15))
    rows.extend([turn(sound=300), dict(turn("FAILED"), profile_hash="0" * 64)])
    results = build_cohorts(rows)
    assert len(results) == 12
    assert [r["profile_hash"] for r in results] == [_PROFILE, _PROFILE] + [
        f"{i:064x}" for i in range(10)
    ]
    assert results[0]["first_p50_ms"] == 200 and results[0]["total"] == 2
    assert results[1]["first_p50_ms"] == 543 and results[1]["total"] == 1
    assert results[2]["failure_rate"] == 0.5 and results[2]["success"] == 1
    assert all(r["total"] == 1 for r in results[3:])


def test_empty_and_cancelled_only_have_no_failure_or_latency_denominator():
    assert build_cohorts([]) == []
    result = cohort([turn("CANCELLED", complete=False)])
    assert result["total"] == 1 and result["success"] == result["first_n"] == 0
    for key in ("first_p50_ms", "first_p95_ms", "server_p50_ms", "mean_cost_cny", "failure_rate"):
        assert result[key] is None
    assert result["gate"] == "insufficient" and result["reasons"] == ["sample"]


@pytest.mark.parametrize(
    ("n", "missing", "gate", "reasons"),
    [
        (4, 0, "insufficient", ["sample"]),
        (4, 2, "insufficient", ["sample", "coverage"]),
        (5, 0, "within", []),
        (5, 2, "insufficient", ["coverage"]),
        (8, 2, "within", []),
    ],
)
def test_coverage_uses_only_successes(n, missing, gate, reasons):
    rows = [turn()] * n + [turn(sound=None)] * missing + [turn("CANCELLED")] * 50
    result = cohort(rows)
    assert result["first_n"] == n and result["success"] == n + missing
    assert result["gate"] == gate and result["reasons"] == reasons


def test_thresholds_are_strict_and_unknown_always_requests_review_when_eligible():
    rows = [turn(sound=2500)] * 19
    exact = cohort([*rows, turn("FAILED")])
    assert exact["failure_rate"] == 0.05 and exact["first_p95_ms"] == 2500
    assert exact["gate"] == "within" and exact["reasons"] == []
    unknown = cohort([*rows, turn("UNKNOWN_OUTCOME")])
    assert unknown["gate"] == "review" and unknown["reasons"] == ["unknown"]
    risks = cohort([turn(sound=2501)] * 5 + [turn("FAILED"), turn("UNKNOWN_OUTCOME")])
    assert risks["failure_rate"] == 2 / 7
    assert risks["gate"] == "review" and risks["reasons"] == ["failure", "latency", "unknown"]
    sparse = cohort([turn("UNKNOWN_OUTCOME")])
    assert sparse["gate"] == "insufficient" and "unknown" in sparse["reasons"]


@pytest.mark.parametrize("bad", [True, False, "12", -1, None, float("nan"), float("inf"), 10**350])
def test_reject_invalid_numbers_without_discarding_valid_successes(bad):
    result = cohort([turn(sound=bad, server=bad, cost=bad), turn(sound=0, server=0, cost=0)])
    assert result["success"] == 2 and result["first_n"] == 1
    assert result["first_p50_ms"] == result["server_p50_ms"] == 0
    assert result["mean_cost_cny"] is None
    json.dumps(result, allow_nan=False)


def test_server_and_client_evidence_are_independent_and_bounded():
    rows = [turn(sound=120000, server=None), turn(sound=120001, server=3.25)]
    rows += [turn(sound=1.5, server=1e12), dict(turn(), metrics={})]
    result = cohort(rows)
    assert result["success"] == 4 and result["first_n"] == 1
    assert result["first_p50_ms"] == 120000 and result["server_p50_ms"] == 3.25
    assert result["mean_cost_cny"] is None


@pytest.mark.parametrize("complete", [False, None, 1, "true"])
def test_partial_accounting_does_not_publish_subset_mean(complete):
    result = cohort([turn()] * 5 + [turn("CANCELLED", complete=complete)])
    assert result["mean_cost_cny"] is None
    assert result["gate"] == "within"


def test_untrusted_group_keys_do_not_escape_in_aggregate():
    assert (
        build_cohorts(
            [
                dict(turn(), agent_version_id="private"),
                dict(turn(), profile_hash="A" * 64),
                dict(turn(), profile_hash="b" * 63),
                dict(turn(), profile_hash=None),
                turn("RESERVED"),
            ]
        )
        == []
    )
