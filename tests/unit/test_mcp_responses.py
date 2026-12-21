"""Offline TOOL-07 adapter and CE-01 bridge checks."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace as Block
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.agent_runtime.mcp_hooks import mcp_artifact_sink
from packages.agent_runtime.tool_artifacts import RunToolArtifacts
from packages.knowledge.blob_store import LocalBlobStore
from packages.mcp.client import (
    MCP_TOOL_OUTPUT_INVALID,
    MCP_TOOL_RESULT_TOO_LARGE,
    MCP_TOOL_RESULT_UNSUPPORTED,
    DispatchState,
    McpCallStatus,
    McpClientAdapter,
    McpConnectionTarget,
)
from packages.mcp.models import McpAuthType
from packages.mcp.responses import ProgressRelay
from tests.support.settings import declared_settings

pytestmark = pytest.mark.asyncio


def resource(**kwargs):
    return Block(type="resource", resource=Block(uri="file:///bin/private", **kwargs))


async def invoke(blocks, *, notify=None, limit=4096, structured=None, **kwargs):
    calls = []

    @asynccontextmanager
    async def factory(target, secret, observation):
        async def call(name, arguments, **options):
            calls.append(name)
            observation.mark_dispatched()
            if notify:
                await notify(options["progress_callback"])
            else:
                assert not options
            return Block(content=blocks, structured_content=structured)

        yield Block(call_tool=call)

    adapter = McpClientAdapter(declared_settings(testing=True, environment="test"), factory)
    target = McpConnectionTarget(uuid4(), "https://example.invalid/mcp", McpAuthType.NONE)
    outcome = await adapter.call_tool(
        target,
        None,
        tool_name="echo",
        arguments={},
        timeout_seconds=3,
        max_result_bytes=limit,
        idempotency_key="write-1",
        **kwargs,
    )
    assert calls == ["echo"]
    assert outcome.dispatch is DispatchState.DEFINITE_RESPONSE
    return outcome


async def test_frozen_output_required_before_staging():
    sink = AsyncMock(return_value="art-" + "a" * 32)
    outcome = await invoke([resource(text="x")], artifact_sink=sink, output_schema={})
    assert outcome.failure_code == MCP_TOOL_OUTPUT_INVALID
    assert outcome.status is McpCallStatus.INDETERMINATE
    sink.assert_not_awaited()


async def test_schema_references_are_offline(monkeypatch):
    remote = Mock(side_effect=AssertionError("unexpected network request"))
    monkeypatch.setattr("urllib.request.urlopen", remote)
    outcome = await invoke([], structured={}, output_schema={"$ref": "https://example.invalid/"})
    remote.assert_not_called()
    assert outcome.failure_code == MCP_TOOL_OUTPUT_INVALID
    schema = {"$defs": {"out": {"type": "object"}}, "$ref": "#/$defs/out"}
    assert (await invoke([], structured={}, output_schema=schema)).status is McpCallStatus.OK


async def test_attachments_round_trip_only_through_run_manifest(tmp_path):
    artifacts = RunToolArtifacts(LocalBlobStore(tmp_path), uuid4(), uuid4())
    manifests = {}
    sink = mcp_artifact_sink(artifacts, name="echo", manifests=manifests)
    blocks = [
        Block(type="text", text="caption"),
        resource(text="first\nsecond"),
        Block(type="image", mime_type="image/png", data="iVBORw0KGgo=", url="https://private"),
        resource(blob="AAEC"),
    ]
    outcome = await invoke(blocks, artifact_sink=sink, structured={"n": 1})
    assert outcome.status is McpCallStatus.OK
    assert outcome.data["content"] == ["caption"]
    assert outcome.data["structured_content"] == {"n": 1}
    summary = json.dumps([outcome.data, manifests])
    assert all(s not in summary for s in ("private", "first", "iVBOR", "AAEC"))
    entries = outcome.data["artifacts"]
    assert [d["size_bytes"] for d in entries] == [12, 8, 3]
    for entry, expected in zip(entries, ["irs", "VBO", "AEC"], strict=True):
        args = {"artifact_ref": entry["artifact_ref"], "offset": 1, "limit": 3}
        assert (await artifacts.read(manifests, args, budget=4096))["content"] == expected
        assert (await artifacts.read({}, args, budget=4096))["error_code"] == "ARTIFACT_NOT_FOUND"


@pytest.mark.parametrize(
    "bad",
    [
        resource(blob="!!"),
        resource(blob="AB=="),
        resource(text="x", blob="AA=="),
        Block(type="image", mime_type="image/svg+xml", data="AA=="),
        Block(type="resource_link", uri="https://private"),
        Block(type="audio"),
    ],
)
async def test_reject_before_staging(bad):
    sink = AsyncMock()
    result = await invoke([resource(text="ok"), bad], artifact_sink=sink)
    assert result.status is McpCallStatus.INDETERMINATE
    assert result.failure_code == MCP_TOOL_RESULT_UNSUPPORTED
    sink.assert_not_awaited()


async def test_aggregate_limits_schema_and_missing_sink():
    sink = AsyncMock()
    for blocks in (
        [resource(text="é" * 300)] * 2,
        [resource(blob="AAAA" * 342)],
        [resource(text="")] * 17,
        [resource(text="x" * 950)],
    ):
        result = await invoke(blocks, limit=1024, artifact_sink=sink)
        assert result.failure_code == MCP_TOOL_RESULT_TOO_LARGE
    blocks = [resource(text="ok")]
    result = await invoke(
        blocks, structured={}, output_schema={"required": ["x"]}, artifact_sink=sink
    )
    assert result.failure_code == MCP_TOOL_OUTPUT_INVALID
    sink.assert_not_awaited()
    assert (await invoke(blocks)).failure_code == MCP_TOOL_RESULT_UNSUPPORTED


@pytest.mark.parametrize(
    "sink",
    [AsyncMock(return_value="https://private"), AsyncMock(side_effect=OSError("/bin/private"))],
)
async def test_staging_failure_keeps_write_uncertain(sink):
    result = await invoke([resource(text="ok")], artifact_sink=sink)
    assert result.status is McpCallStatus.INDETERMINATE
    assert result.data is None and "private" not in repr(result)


async def test_numeric_progress_is_call_local_and_best_effort():
    received = []
    callbacks = []

    async def observe(progress, total):
        received.append((progress, total))
        if progress == 1:
            raise RuntimeError

    async def notify(callback):
        callbacks.append(callback)
        for value in [float("nan"), -1, True, 1, 1, 0, 3, 2]:
            await callback(value, 2, "https://private")

    outcome = await invoke([], notify=notify, progress_callback=observe)
    await callbacks[0](3, None, None)
    assert received == [(1, 2), (2, 2)]
    assert outcome.status is McpCallStatus.OK


async def test_progress_is_bounded():
    sink = AsyncMock()
    relay = ProgressRelay(sink)
    for i in range(100):
        await relay(i, None, None)
    assert sink.await_count == 32
    await asyncio.wait_for(ProgressRelay(lambda *_: asyncio.sleep(5))(1, None, None), 1)
