"""Exercise offload across graph node checkpoints and real local storage."""

import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.agent_runtime.micro_compact import micro_compact_tool_observations
from packages.agent_runtime.tool_artifacts import RunToolArtifacts
from packages.agent_runtime.tool_offload import READ_ARTIFACT, read_tool_artifact_definition
from packages.knowledge.blob_store import LocalBlobStore
from packages.tools.contracts import ToolResult
from tests.unit.test_ce02_context_overflow import _fixture


def _runtime(tmp_path):
    graph, state = (fixture := _fixture()).graph, fixture.state
    graph.service = SimpleNamespace(
        artifact_recorder=None, tool_artifact_store=LocalBlobStore(tmp_path)
    )
    state["runtime"].update(
        max_parallel_reads=3, tool_output_offload={"enabled": True, "threshold_bytes": 8192}
    )
    state["tool_definitions"][READ_ARTIFACT] = read_tool_artifact_definition(identity=READ_ARTIFACT)
    return graph, state


async def _execute(graph, state, name, **arguments):
    call = {"tool_call_id": "cycle", "name": name, "arguments": arguments}
    state.update(proposed_tool_calls=[call], pending_tool_calls=[call])
    update = await graph.read_execute(state)
    state.update(update)
    state.update(await graph.observation(state))
    return update, json.loads(state["messages"][-1].content)


@pytest.mark.asyncio
async def test_mcp_result_beyond_context_limit_read_after_restart(tmp_path):
    graph, state = _runtime(tmp_path)
    data = {"content": [{"text": "a" * 300000}, {"text": "唯一末行"}]}

    async def execute(*_args):
        return ToolResult.success(data)

    graph._execute_published_read = execute
    update, stub = await _execute(graph, state, "mcp_rows")
    assert stub["offloaded"] and "唯一末行" not in str(stub)
    assert update["executed_observations"]["cycle"].data is None
    assert len(str(update)) < 4000
    assert state["staged_tool_artifacts"] == {}
    ref = stub["artifact_ref"]
    restored, _ = _runtime(tmp_path)
    restored.context, restored.run = graph.context, graph.run
    state["offloaded_tool_outputs"] = json.loads(json.dumps(state["offloaded_tool_outputs"]))
    _, read = await _execute(
        restored, state, READ_ARTIFACT, artifact_ref=ref, unit="lines", pattern="唯一"
    )
    assert read["trust"] == "UNTRUSTED"
    assert "唯一末行" in read["data"]["content"]
    assert len(state["offloaded_tool_outputs"]) == 1
    _, missing = await _execute(restored, state, READ_ARTIFACT, artifact_ref="../other")
    assert missing["error_code"] == "ARTIFACT_NOT_FOUND"


@pytest.mark.asyncio
async def test_scoped_read_integrity_no_eviction_and_bounded_pages(tmp_path):
    reader = RunToolArtifacts(LocalBlobStore(tmp_path), uuid4(), uuid4())
    manifests = {}
    refs = []
    for index in range(11):
        body = "汉语😀\n" * 500 + str(index)
        payload = await reader.stage(
            name="rows",
            result=ToolResult.success(body),
            config={"threshold_bytes": 1},
            budget=1000,
            manifests=manifests,
        )
        refs.append(payload["artifact_ref"])
    assert len(manifests) == 11
    args = {"artifact_ref": refs[0], "unit": "bytes", "limit": 8000}
    text = ""
    while True:
        page = await reader.read(manifests, args, budget=900)
        text += page["content"]
        assert len(page["content"].encode()) < 900
        if not page["has_more"]:
            break
        args["offset"] = page["next_offset"]
    assert text == "汉语😀\n" * 500 + "0"
    for other in (replace(reader, workspace_id=uuid4()), replace(reader, run_id=uuid4())):
        assert (await other.read(manifests, args, budget=900))[
            "error_code"
        ] == "ARTIFACT_UNAVAILABLE"
    digest = manifests[refs[0]]["digest"]
    (tmp_path / reader._key(digest)).write_bytes(b"wrong")
    assert (await reader.read(manifests, args, budget=900))["error_code"] == "ARTIFACT_UNAVAILABLE"


@pytest.mark.asyncio
async def test_microcompaction_preserves_recoverable_inline_and_approval(tmp_path):
    graph, state = _runtime(tmp_path)
    raw = "text" * 500
    state["proposed_tool_calls"] = [{"tool_call_id": "c", "name": "write"}]
    state["executed_observations"] = {
        "c": ToolResult.success(raw, approval_decision="APPROVED", approval_execution="SUCCEEDED")
    }
    update = await graph.observation(state)
    inline = update["messages"][-1]
    assert json.loads(inline.content)["data"] == raw
    compacted, report = micro_compact_tool_observations(
        [inline], keep_recent_tool_messages=0, pressure_trigger_ratio=0
    )
    assert report.compacted_count == 1
    stub = json.loads(compacted[0].content)
    assert stub["approval_decision"] == "APPROVED"
    assert stub["approval_execution"] == "SUCCEEDED" and stub["trust"] == "UNTRUSTED"
    page = await graph._tool_artifacts().read(
        update["offloaded_tool_outputs"], {"artifact_ref": stub["artifact_ref"]}, budget=4000
    )
    assert page["content"] == raw


@pytest.mark.asyncio
async def test_storage_failure_preserves_committed_action_and_excludes_sensitive_errors(tmp_path):
    graph, state = _runtime(tmp_path)

    async def fail(*_args):
        raise OSError("unsafe path")

    graph.service.tool_artifact_store.put = fail
    state["proposed_tool_calls"] = [{"tool_call_id": "c", "name": "write"}]
    state["executed_observations"] = {
        "c": ToolResult.success(
            "x" * 20000, approval_decision="APPROVED", approval_execution="SUCCEEDED"
        )
    }
    update = await graph.observation(state)
    payload = json.loads(update["messages"][-1].content)
    assert payload["status"] == "SUCCESS" and payload["approval_execution"] == "SUCCEEDED"
    assert payload["artifact_error"] == "ARTIFACT_UNAVAILABLE"
    assert "unsafe path" not in str(update) and "artifact_ref" not in payload
    for tool, result in (
        ("search_knowledge", ToolResult.success("x" * 9000)),
        ("query_wiki", ToolResult.success("x" * 9000)),
        ("rows", ToolResult.failure("ERROR", "sensitive" * 1000)),
    ):
        assert await graph._stage_observation(state, tool, result, {}) is None


@pytest.mark.asyncio
async def test_legacy_checkpoint_and_disabled_runtime(tmp_path):
    graph, state = _runtime(tmp_path)
    state["runtime"].pop("tool_output_offload")
    legacy = read_tool_artifact_definition()
    state["tool_definitions"] = {legacy.identity: legacy}
    state["offloaded_tool_outputs"] = {"old": {"content": "legacy", "tool": "rows"}}
    _, page = await _execute(graph, state, legacy.identity, artifact_ref="old")
    assert page["data"]["content"] == "legacy"
    assert not graph._is_artifact_reader(state, READ_ARTIFACT)
    assert not list(tmp_path.iterdir())
