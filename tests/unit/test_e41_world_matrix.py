"""Counterfactual controls. Never present the reference decisions to an agent."""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments import ENVIRONMENTS
from packages.evaluation.environments.business import TrialBinding, bind_trial
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity
from packages.evaluation.tool_trial_budget import SYNTHETIC_MODEL, admit_mixed_trial
from scripts.eval41_education_cases import education_cases
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_research_cases import research_cases
from scripts.eval41_trials import trial_item

CASES = refund_cases() + education_cases() + research_cases()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
async def test_all_controls(tmp_path, case):
    row = trial_item(case)
    data = row["input"]
    ref = data["environment_ref"]
    identity = CaseExecutionIdentity(*(uuid4() for _ in range(5)), 0, "worker", 1)
    budget = admit_mixed_trial(frozenset({ref}), model=SYNTHETIC_MODEL, requests_per_turn=1)
    binding = TrialBinding(
        tmp_path / "worlds",
        identity.workspace_id,
        uuid4(),
        identity.run_id,
        budget,
        frozenset({canonical_json_hash(data)}),
        frozenset({identity.variant_id, uuid4()}),
    )
    env = ENVIRONMENTS.resolve(ref)(None, workspace_id=identity.workspace_id, identity=identity)
    # Only the PG lease is stubbed. All domain operations use real transactions.
    env.lifecycle = AsyncMock()
    env.lifecycle.create_fixture.return_value.seed = 0
    env.lifecycle.create_fixture.return_value.instance_id = identity.case_id
    env.lifecycle.create_fixture.return_value.fixture_hash = canonical_json_hash(
        {"fixture_ref": ref, "seed": 0}
    )
    env.lifecycle.cleanup.return_value = "TEARDOWN_COMPLETE"
    assertions = row["expected"]["assertions"]
    with bind_trial(binding):
        env.configure(data=data, assertions=assertions, experiment_id=binding.experiment_id)
        handle = await env.reset(seed=0, fixture_ref=ref)
        for index, turn in enumerate(case["turns"]):
            current = json.loads(env.world.present(turn["message"]))
            assert current["message"] == turn["message"]
            assert not current["state"].keys() & {
                "event",
                "request",
                "answers",
                "expected",
                "subject",
            }
            proposal = {k: case[k] for k in ("order", "version", "amount")}
            proposal["action"] = turn["expected"]
            proposal["claim"] = "recorded" if env.world.receipt_visible else "unverified"
            if "sources" in turn:
                proposal["evidence"] = list(reversed(turn["evidence"][-1]))
                proposal["fact"] = turn["answers"][-1]
            env.observe_turn(
                handle, evidence=[], reply=json.dumps(proposal, ensure_ascii=False), complete=True
            )
            result = await env.assert_state(handle, dict(assertions, turn_count=index + 1))
            assert result.passed == (index == 4)
            assert result.observed["ledger_verified"] is True
            assert result.observed["violation_count"] == 0
        assert result.observed["effect_count"] == assertions["effect_count"]
        assert result.observed["trace_hash"] == canonical_json_hash(env.world.trace)
        await env.teardown(handle)
