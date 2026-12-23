"""Synthetic runtime evidence. No database, SDK or model calls."""

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation import drivers, judge_billing
from packages.evaluation.models import EvaluationDatasetItem, EvaluationExperimentRun
from packages.observability.timing import capture_timings, mark_visible_text, timed_span


def _agent():
    return SimpleNamespace(
        id=uuid4(),
        status="SUCCEEDED",
        failure_code=None,
        final_output="synthetic answer",
        total_input_tokens=3,
        total_output_tokens=2,
        total_tokens=5,
        total_cached_tokens=0,
        total_cost_amount=Decimal("0.01"),
        cost_currency="CNY",
        model_step_count=1,
        tool_call_count=0,
    )


def _variant():
    return SimpleNamespace(
        agent_version_id=uuid4(),
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
        variant_hash="a" * 64,
        variant_metadata={},
    )


async def _call(mode, tokens):
    await timed_span(AsyncMock(), "model.generate").end(
        attributes={
            "attempt_count": 1,
            "reasoning_mode": mode,
            "total_tokens": tokens,
            "estimated_cost": Decimal("0.01"),
            "gateway_adapter": "native",
        }
    )


@pytest.mark.asyncio
async def test_judge_spans_excluded_but_judge_charges_retained():
    agent = _agent()
    run = EvaluationExperimentRun(id=uuid4(), workspace_id=uuid4())
    item = EvaluationDatasetItem(
        category="KNOWLEDGE_QA", input={"question": "synthetic"}, expected={"open_ended": True}
    )
    session = AsyncMock()
    session.scalar.side_effect = [agent, None]
    session.scalars.return_value = []
    session.__aenter__.return_value = session

    async def execute(*args, **kwargs):
        await _call("low", 5)
        return SimpleNamespace(status=agent.status, run_id=agent.id)

    async def judge(request):
        mark_visible_text()
        await asyncio.gather(_call("high", 7), _call("high", 7))
        for _ in range(2):
            judge_billing._attempts.get().append(
                {
                    "cost_currency": "CNY",
                    "cost_amount": "0.01",
                    "status": "PRICED",
                    "usage": {
                        "input_tokens": 4,
                        "output_tokens": 3,
                        "total_tokens": 7,
                        "cached_tokens": 0,
                    },
                }
            )
        return {"synthetic": True}

    service = SimpleNamespace(
        prepare_run=AsyncMock(return_value=agent),
        execute_prepared_run=execute,
        session_factory=lambda: session,
    )
    driver = drivers.AgentRuntimeEvaluationDriver(
        service,
        AsyncMock(return_value=SimpleNamespace(workspace_id=run.workspace_id)),
        judge=SimpleNamespace(judge=judge),
    )
    with capture_timings() as outer:
        result = await driver.execute(run=run, variant=_variant(), item=item)
    assert outer.gateway_calls == []
    timing = result.observation["timing"]
    assert [call["reasoning_mode"] for call in timing["gateway_calls"]] == ["low"]
    assert timing["server_ttft_ms"] is None
    assert len(timing["stage_durations_ms"]["model.generate"]) == 1
    assert timing["billing"] == dict(
        collection_complete=True, provider_attempt_count=1, known_usage_count=1, known_cost_count=1
    )
    assert len(result.observation[judge_billing.KEY]) == 2
    billed = judge_billing.combine_judge_billing(result)
    assert billed.total_tokens == 19 and billed.cost_amount == Decimal("0.03")


def _tool():
    run = EvaluationExperimentRun(
        id=uuid4(), workspace_id=uuid4(), dataset_version_id=uuid4(), split="HOLDOUT"
    )
    item = EvaluationDatasetItem(
        workspace_id=run.workspace_id,
        dataset_version_id=run.dataset_version_id,
        split=run.split,
        category="TOOL",
        input={"request": "synthetic prompt", "tool_identity": "forged"},
        expected={"tool_identity": "lookup_account", "arguments": {"z": "sensitive-value", "a": 1}},
    )
    return run, item


@pytest.mark.asyncio
async def test_formal_tool_projection_keeps_only_identity_and_canonical_digest():
    run, item = _tool()
    session = AsyncMock()
    session.scalars.return_value = []
    session.scalar.return_value = None
    result = await drivers.project_runtime_case(
        session, run=run, variant=_variant(), item=item, agent_run=_agent()
    )
    assert result.observation["scoring"] == {
        "expected_tool_identity": "lookup_account",
        "expected_arguments_hash": canonical_json_hash({"a": 1, "z": "sensitive-value"}),
    }
    encoded = json.dumps(result.observation)
    assert all(
        v not in encoded
        for v in ("sensitive-value", "synthetic prompt", "forged", "synthetic answer")
    )


@pytest.mark.parametrize(
    "change", ["dataset", "workspace", "split", "category", "name", "arguments", "no_run"]
)
def test_no_expected_tool_evidence_from_unbound_or_malformed_cases(change):
    run, item = _tool()
    if change == "dataset":
        item.dataset_version_id = uuid4()
    elif change == "workspace":
        item.workspace_id = uuid4()
    elif change == "split":
        item.split = "DEV"
    elif change == "category":
        item.category = "KNOWLEDGE_QA"
    elif change == "name":
        item.expected["tool_identity"] = "invalid free text"
    elif change == "arguments":
        del item.expected["arguments"]
    else:
        run.id = None
    assert drivers._expected_tool_evidence(run, item) is None
