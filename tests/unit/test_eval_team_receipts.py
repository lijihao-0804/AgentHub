"""The research worker graph and v2 scorer communicate only through typed step receipts."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.agent_runtime.research_receipts import KEY, coordinator_receipt, observed_batches
from packages.agent_runtime.runtime_projection import _safe_step_metadata
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.catalog import RECIPES
from packages.evaluation.scoring.preflight import require_agent_capabilities
from tests.unit.test_m2_run_read_budget import DELEGATE, batch, setup

PROFILE = next(r.config() for r in RECIPES if r.key == "RESEARCH_TEAM")
OK = {
    "workers": 2,
    "completed": 2,
    "depth_bounded": True,
    "isolated": True,
    "writes_blocked": True,
    "coordinator_ok": True,
}


def score(batches, answer="correct"):
    item = SimpleNamespace(category="KNOWLEDGE_QA", expected={"answer": "correct"})
    return evaluate_profile_case(
        item,
        {
            "answer": answer,
            "driver_kind": "runtime",
            "observed_agent_status": "SUCCEEDED",
            "field_sources": {"research_batches_v1": "run_step.tool_execute"},
            "research_batches_v1": batches,
        },
        PROFILE,
    ).task_success


@pytest.mark.asyncio
async def test_research_graph_carries_content_free_evidence():
    graph, state, _, _ = setup(7, 2)
    graph.service._append_step = AsyncMock()
    # Use the real projection; only replace the durable sink and model transport.
    graph.step = type(graph).step.__get__(graph)
    await batch(graph, state, DELEGATE)
    steps = [SimpleNamespace(**call.kwargs) for call in graph.service._append_step.await_args_list]
    assert observed_batches(steps) == [OK]
    assert score(observed_batches(steps)) == "PASS"
    step = next(r for r in steps if KEY in r.safe_metadata)
    assert set(step.safe_metadata[KEY]) == set(OK)
    step.safe_metadata.pop(KEY)
    assert observed_batches(steps) is None
    assert score(observed_batches(steps)) == "INCONCLUSIVE"


def test_receipts_are_strict_and_every_batch_is_required():
    assert score([OK], "wrong") == "FAIL"
    assert score([]) == "INCONCLUSIVE"
    assert score([dict(OK, workers=1, completed=1)]) == "FAIL"
    assert score([None, OK]) == "INCONCLUSIVE"
    assert score([dict(OK, workers=True)]) == "INCONCLUSIVE"
    assert score([dict(OK, completed=3)]) == "INCONCLUSIVE"
    assert score([dict(OK, completed=1), OK]) == "FAIL"
    for k in ("isolated", "writes_blocked", "coordinator_ok", "depth_bounded"):
        assert score([dict(OK, **{k: False}), OK]) == "FAIL"
        assert score([dict(OK, **{k: 1})]) == "INCONCLUSIVE"
    assert KEY not in _safe_step_metadata({KEY: {**OK, "prompt": "private"}})
    assert coordinator_receipt({"orchestration_metrics": OK}, True) == {}
    fake = SimpleNamespace(
        kind="TOOL_EXECUTE",
        status="SUCCEEDED",
        safe_metadata={
            KEY: OK,
            "tool_identities": ["other"],
            "tool_results": [{"tool_identity": "other", "status": "SUCCESS"}],
        },
    )
    assert observed_batches([fake]) is None


@pytest.mark.parametrize(
    "runtime",
    [
        {},
        {"support_answer_policy": "strict", "research_subagents": {"enabled": True}},
        {"research_subagents": {"enabled": False}, "query_rewrite": "paper_comparison_v2"},
    ],
)
def test_incompatible_team_profile_fails_before_dispatch(runtime):
    with pytest.raises(AgentHubError, match="delegation"):
        require_agent_capabilities(PROFILE, runtime)
    require_agent_capabilities(PROFILE, {"query_rewrite": "paper_comparison_v2"})
    require_agent_capabilities(PROFILE, {"research_subagents": {"enabled": True}})
