"""A synthetic improvement never authorizes an independent trial."""

import json

import pytest

from scripts import convergence_retrieval as probe
from scripts.ctx49_risk import upper


@pytest.mark.asyncio
async def test_probe_separates_displaced_documents_and_noop_requests():
    result = await probe.review()
    assert result["decision"] == "engineering_only" and result["formal_exposures"] == 0
    assert result["changed_evidence"] == 3
    assert result["gained_complete"] == 2
    assert result["lost_complete"] == 1
    assert "previously_complete_context_lost" in result["reasons"]
    assert sum(result["baseline_incomplete_by_stage"].values()) == 3
    assert not any(q in json.dumps(result, ensure_ascii=False) for q in probe.QUESTIONS)

    empty = await probe.review(receiver=lambda _: [])
    assert empty["changed_evidence"] == empty["gained_complete"] == 0
    assert "no_effective_input_difference" in empty["reasons"]
    assert "no_recovered_context" in empty["reasons"]


@pytest.mark.asyncio
async def test_probe_compares_repeated_executions_without_caching_a_result():
    count = 0

    def lose_second_pass(request):
        nonlocal count
        count += 1
        return probe._record_request(request) if count <= 2 * len(probe.QUESTIONS) else []

    result = await probe.review(receiver=lose_second_pass)
    assert "unstable_development_fixture" in result["reasons"]
    assert count == 4 * len(probe.QUESTIONS)


def test_repeated_attempts_not_counted_as_independent_clean_families():
    plan = probe._minimum_families()
    n = plan["independent_families"]
    assert plan["upper_if_clean"] <= plan["target"]
    assert upper(0, n - 1, tests=plan["risk_tests"]) > plan["target"]
