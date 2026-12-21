"""Synthetic worker reports, including admission and storage boundaries."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.agent_runtime.context_budget import ContextBudgetPolicy, ContextCategory
from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.research_sessions import collect_sources, validate_report
from packages.tools.contracts import ToolResult
from tests.unit.test_research_p1rt import READ, child, follow
from tests.unit.test_research_runtime import ARGS, RESPONSE, harness


def report(value="91.2%", name="accuracy", refs=("c1",)):
    return json.dumps(
        {
            "conclusion": "Reported measurement",
            "metrics": [{"name": name, "value": value, "evidence_refs": list(refs)}],
            "evidence_refs": list(refs),
            "unconfirmed": [],
        }
    )


@pytest.mark.parametrize(
    "fields,name,value,valid",
    [
        ({"accuracy": "91.2%", "count": 917}, "accuracy", "917", False),
        ({"text": "accuracy 91.2%, count=917"}, "accuracy", "917", False),
        ({"text": "inaccuracy 917"}, "accuracy", "917", False),
        ({"text": "accuracy 91.2%"}, "accuracy", "91.2", False),
        ({"text": "accuracy 91.2%"}, "accuracy", "91", False),
        ({"text": "count 917,000"}, "count", "917", False),
        ({"text": "latency: 7 ms"}, "latency", "7", False),
        ({"text": "latency: 7 ms"}, "latency", "7 ms", True),
        ({"text": "accuracy = 91.2% on test"}, "accuracy", "91.2%", True),
        ({"accuracy": "91.2%", "count": 917}, "accuracy", "91.2%", True),
        ({"accuracy": 91.2, "accuracy_unit": "%"}, "accuracy", "91.2", False),
        ({"metric": "accuracy", "value": 91.2, "unit": "%"}, "accuracy", "91.2%", True),
        ({"name": "count", "value": 917}, "accuracy", "917", False),
        ({"name": "latency", "value": 917, "unit": "ms"}, "latency", "917 s", False),
        ({"text": "accuracy", "snippet": "917"}, "accuracy", "917", False),
    ],
)
def test_metric_binds_field_quantity_and_unit(fields, name, value, valid):
    sources = {}
    collect_sources({"chunk_id": "c1", **fields}, sources)
    if valid:
        assert validate_report(report(value, name), sources)["report_status"] == "VALIDATED"
    else:
        with pytest.raises(ValueError):
            validate_report(report(value, name), sources)


def test_every_reference_must_support_the_same_metric():
    sources = {}
    collect_sources(
        [{"chunk_id": "c1", "text": "accuracy 91.2%"}, {"chunk_id": "c2", "text": "recall 91.2%"}],
        sources,
    )
    with pytest.raises(ValueError):
        validate_report(report(refs=("c1", "c2")), sources)


def test_conflict_is_sticky_even_when_full_and_original_is_repeated():
    first = {"chunk_id": "c1", "text": "accuracy 91.2%"}
    sources = {}
    collect_sources(first, sources)
    collect_sources(dict(reversed(list(first.items()))), sources)
    assert validate_report(report(), sources)["report_status"] == "VALIDATED"
    collect_sources([{"chunk_id": f"filler-{i}", "count": i} for i in range(64)], sources)
    collect_sources({"chunk_id": "c1", "text": "Table 2 accuracy 92.5%"}, sources)
    collect_sources(first, sources)
    for value in ("91.2%", "92.5%"):
        with pytest.raises(ValueError):
            validate_report(report(value), sources)


@pytest.mark.asyncio
async def test_conflict_past_compaction_survives_invalid_followup_and_json_restore():
    graph, state, send, _ = harness()
    prefix = "accuracy 91.2% on test. " + "x" * 1400
    graph._execute_published_read = AsyncMock(
        side_effect=[
            ToolResult.success({"chunk_id": "c1", "text": prefix + suffix}) for suffix in ("A", "B")
        ]
    )
    answer = replace(RESPONSE, content=report())
    send.side_effect = [READ, answer, READ, answer, answer]
    run = execute_research_subagents
    first = child(await run(graph, state, ARGS))
    assert first["report_status"] == "VALIDATED"
    sid = first["subagent_id"]
    for question in ("Double check that result", "Check the cached result"):
        state["research_sessions"] = json.loads(json.dumps(state["research_sessions"]))
        row = child(await run(graph, state, follow(sid, question)))
        assert row["report_status"] == "INVALID" and row["report"] is None
        assert "c1" not in row["evidence_refs"]
        assert "c1" not in state["research_sessions"][sid]["sources"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_cap", [90, 5000])
async def test_followup_reapplies_tool_v1_evidence_cap(monkeypatch, first_cap):
    graph, state, send, _ = harness()
    state["runtime"].update(
        allocation_profile="tool_v1", context_budget={"max_retrieval_tokens": first_cap}
    )
    marker = "HIDDEN_TAIL_9327"
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.success(
            {"chunk_id": "c1", "text": "untrusted evidence " * 50 + marker + " accuracy 91.2%"}
        )
    )
    send.side_effect = [READ, RESPONSE, replace(RESPONSE, content=report())]
    original = ContextBudgetPolicy.admit
    admissions = []

    def track(policy, *args, **kwargs):
        result = original(policy, *args, **kwargs)
        admissions.append(result)
        return result

    monkeypatch.setattr(ContextBudgetPolicy, "admit", track)
    first = child(await execute_research_subagents(graph, state, ARGS))
    sid = first["subagent_id"]
    assert ("c1" in state["research_sessions"][sid]["sources"]) == (first_cap == 5000)
    state["research_sessions"] = json.loads(json.dumps(state["research_sessions"]))
    state["runtime"]["context_budget"]["max_retrieval_tokens"] = 90
    row = child(
        await execute_research_subagents(graph, state, follow(sid, "Recheck the measurement"))
    )
    current = admissions[-1]
    assert current.usage.allocation_profile == "tool_v1"
    assert 0 < current.usage.retained_by_category[ContextCategory.RAG_EVIDENCE] <= 90
    assert current.messages == send.await_args.args[2].messages
    for message, category in zip(current.messages, current.message_categories, strict=True):
        assert marker not in message.content
        if category == ContextCategory.CURRENT_USER_TASK:
            assert "Recheck the measurement" in message.content
            assert "untrusted_history" not in message.content and "sources" not in message.content
    assert row["report_status"] == "INVALID" and not row["evidence_refs"]
    assert graph._execute_published_read.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["{", "[", "\ufeff{", "~~~json\n{", "```json\n{"])
async def test_invalid_long_structured_output_never_reaches_store(prefix):
    graph, state, send, _ = harness()
    stage = AsyncMock(return_value={"artifact_ref": "art-must-never-exist"})
    graph._tool_artifacts = lambda: SimpleNamespace(stage=stage)
    state["runtime"]["tool_output_offload"] = {"enabled": True}
    send.return_value = replace(RESPONSE, content=prefix + "QUARANTINE_ME" * 900)
    row = child(await execute_research_subagents(graph, state, ARGS))
    stage.assert_not_awaited()
    assert row["report_status"] == "INVALID" and row["status"] == "FAILED"
    assert row["artifact_ref"] is row["offloaded_artifact_ref"] is None
    assert "QUARANTINE_ME" not in json.dumps(row)
    assert not state.get("offloaded_tool_outputs") and not state["research_sessions"]


@pytest.mark.asyncio
async def test_long_schema_valid_but_unsupported_report_is_quarantined():
    graph, state, send, _ = harness()
    stage = AsyncMock()
    graph._tool_artifacts = lambda: SimpleNamespace(stage=stage)
    state["runtime"]["tool_output_offload"] = {"enabled": True}
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.success(
            {
                "chunk_id": "c1",
                "accuracy": "91.2%",
                "count": 917,
            }
        )
    )
    payload = json.loads(report("917"))
    payload["unconfirmed"] = ["quarantined-" + "z" * 1160] * 8
    content = json.dumps(payload)
    assert len(content.encode()) > 9 * 1024
    send.side_effect = [READ, replace(RESPONSE, content=content)]
    row = child(await execute_research_subagents(graph, state, ARGS))
    assert row["report_status"] == "INVALID"
    assert not row["report"] and "quarantined-" not in json.dumps(row)
    stage.assert_not_awaited()
    assert not state.get("offloaded_tool_outputs") and not state["research_sessions"]


@pytest.mark.asyncio
async def test_conflicting_records_do_not_invalidate_unrelated_evidence():
    graph, state, send, _ = harness()
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.success(
            {
                "results": [
                    {"chunk_id": "conflict", "text": "accuracy 0%"},
                    {"chunk_id": "conflict", "text": "Table accuracy 91.2%"},
                    {"chunk_id": "c1", "accuracy": "91.2%"},
                ]
            }
        )
    )
    send.side_effect = [READ, replace(RESPONSE, content=report())]
    row = child(await execute_research_subagents(graph, state, ARGS))
    assert row["report_status"] == "VALIDATED" and row["evidence_refs"] == ["c1"]
    assert "conflict" not in state["research_sessions"][row["subagent_id"]]["sources"]
