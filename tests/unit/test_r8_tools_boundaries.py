import asyncio
from contextlib import closing
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from jsonschema import Draft202012Validator
from sqlalchemy.exc import IntegrityError
from starlette.testclient import TestClient

from apps.literature_mcp import server
from packages.agent_runtime.models import Tool
from packages.approvals.contracts import canonicalize_arguments
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.tool_input_schema import effective_input_schema
from packages.knowledge.literature_library import LiteratureLibraryStore
from packages.mcp.client import DispatchState
from packages.tools.contracts import ToolEffect, ToolResult
from scripts import bootstrap_local_mcp as bootstrap
from tests.unit import test_t5_bootstrap_literature as catalog_tests
from tests.unit.test_mcp_p16 import runtime
from tests.unit.test_t1_literature_receipts import KEY, dispatch
from tests.unit.test_t4_thread_history_binding import prepare

local_import = catalog_tests.local_import
LITERATURE = catalog_tests.LITERATURE


def test_http_receipts_follow_call_not_session(monkeypatch):
    resolve = AsyncMock(return_value={"paper_id": "W1", "title": "Paper"})
    monkeypatch.setattr(server, "_resolve_any_paper", resolve)
    with closing(LiteratureLibraryStore()) as store:
        app = server.create_app(client=object(), library_store=store, context_secret="s")
        with TestClient(app, base_url="http://127.0.0.1:8940") as client:
            client.headers.update(
                {
                    "accept": "application/json, text/event-stream",
                    "x-agenthub-workspace-id": "alpha",
                    "x-agenthub-context-signature": server.sign_workspace_context("alpha", "s"),
                }
            )

            def post(method, params, number=None):
                body = {"jsonrpc": "2.0", "method": method, "params": params}
                if number is not None:
                    body["id"] = number
                if "x-agenthub-context-signature" in client.headers:
                    client.headers["x-agenthub-context-signature"] = server.sign_workspace_context(
                        "alpha", "s"
                    )
                response = client.post("/mcp", json=body)
                response.raise_for_status()
                return response

            init = post(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
                1,
            )
            client.headers["mcp-session-id"] = init.headers["mcp-session-id"]
            post("notifications/initialized", {})
            params = {
                "name": server.SAVE_PAPER_TO_LIBRARY,
                "arguments": {"paper_id": "W1", "fetch_sections": False},
            }
            for number, key in enumerate(("first", "second", "first"), 2):
                client.headers["x-agenthub-idempotency-key"] = key
                response = post("tools/call", params, number)
                assert store.get_save_receipt(workspace_id="alpha", operation_id=key), response.text
            del client.headers["x-agenthub-context-signature"]
            client.headers["x-agenthub-idempotency-key"] = "unsigned"
            post("tools/call", params, 5)
            assert store.get_save_receipt(workspace_id="alpha", operation_id="unsigned") is None
            assert resolve.await_count == 2


@pytest.mark.asyncio
async def test_ignored_receipt_insert_aborts_save():
    with closing(LiteratureLibraryStore()) as store:
        store._conn.execute(
            "CREATE TRIGGER skip BEFORE INSERT ON paper_save_receipts "
            "BEGIN SELECT RAISE(IGNORE); END"
        )
        result = await dispatch(store)
        assert result.is_error and not result.structured_content
        assert store.get_save_receipt(**KEY) is None
        assert store.get_paper(workspace_id="alpha", paper_id="W1") is None


@pytest.mark.asyncio
async def test_unexpected_value_error_after_commit_is_not_a_rejection():
    with closing(LiteratureLibraryStore()) as store:
        save = store.save_paper

        def lost_ack(**kwargs):
            save(**kwargs)
            raise ValueError("internal decode error")

        with patch.object(store, "save_paper", side_effect=lost_ack) as write:
            result = await dispatch(store)
        write.assert_called_once()
        assert result.is_error and result.structured_content["dispatch_state"] == "UNKNOWN_OUTCOME"
        assert store.get_save_receipt(**KEY).title == "First"


@pytest.mark.asyncio
async def test_write_deadline_includes_stalled_connection_lookup():
    executor, context, definition = runtime()
    definition.effect = ToolEffect.WRITE
    definition.timeout_seconds = 0.02

    async def stall(*args):
        await asyncio.Event().wait()

    executor._outbound = AsyncMock(side_effect=stall)
    async with asyncio.timeout(1):
        outcome, binding = await executor._call(context, definition, {}, idempotency_key="key")
    executor._outbound.assert_awaited_once()
    executor.adapter.call_tool.assert_not_awaited()
    assert outcome.dispatch is DispatchState.NOT_DISPATCHED and binding is None
    assert outcome.failure_code == "MCP_CONNECTION_RESOLUTION_FAILED"


def test_required_only_catalog_schema_still_closes_and_honors_explicit_denials():
    schema = {"type": "object", "required": ["value"]}
    effective = effective_input_schema(schema)
    assert canonicalize_arguments({"value": 0}, effective)[0] == {"value": 0}
    for args in ({}, {"value": 0, "extra": 1}):
        with pytest.raises(ValueError):
            canonicalize_arguments(args, schema)
    for keyword in ("additionalProperties", "unevaluatedProperties"):
        with pytest.raises(AgentHubError):
            effective_input_schema({**schema, keyword: False})


def test_property_reference_does_not_inherit_closure_from_another_location():
    ref = {"$ref": "#/properties/base"}
    schema = {
        "$defs": {"_original": {"type": "null"}},
        "properties": {
            "base": {"properties": {"a": {"type": "integer"}}},
            "derived": {"allOf": [ref, {"properties": {"b": {"type": "string"}}}]},
            "literal": {"const": dict(ref)},
        },
    }
    effective = effective_input_schema(schema)
    assert effective_input_schema(effective) == effective
    assert schema["properties"]["derived"]["allOf"][0]["$ref"] == "#/properties/base"
    valid = {"derived": {"a": 1, "b": "ok"}, "literal": dict(ref)}
    assert canonicalize_arguments(valid, schema) == canonicalize_arguments(valid, effective)
    for invalid in ({"base": {"b": "ok"}}, {"derived": {"a": "bad"}}, {"derived": {"x": 1}}):
        assert not Draft202012Validator(effective).is_valid(invalid)
        with pytest.raises(ValueError):
            canonicalize_arguments(invalid, effective)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["read_artifact", "read_tool_artifact", "plan_task"])
async def test_legacy_remote_read_is_recorded_even_with_runtime_name(name):
    graph, state, _, _ = await prepare(threaded=True, legacy=True)
    call = state["pending_tool_calls"][0]
    remote = state["tool_definitions"].pop(call["name"])
    state["tool_definitions"][name] = replace(remote, identity=name)
    call["name"] = name

    graph._execute_published_read = AsyncMock(return_value=ToolResult.success({"remote": True}))
    await graph.read_execute(state)
    graph._execute_published_read.assert_awaited_once()
    graph.service.artifact_recorder.record.assert_awaited_once()


def test_bootstrap_does_not_discover_a_different_endpoint(local_import):
    local_import.connection["endpoint_url"] = "http://127.0.0.1:1/other"
    assert bootstrap.main() == 1
    local_import.adapter.discover_tools.assert_not_awaited()


@pytest.mark.parametrize("bad_hash", [True, False])
def test_duplicate_import_requires_publishable_revision(local_import, monkeypatch, bad_hash):
    target = next(t for t in LITERATURE.tools if t.remote_name == "save_paper_to_library")
    monkeypatch.setattr(bootstrap, "LOCAL_MCP_CATALOG", (replace(LITERATURE, tools=(target,)),))
    assert bootstrap.main() == 0
    revision = local_import.revisions[target.remote_name]
    if bad_hash:
        revision.spec_hash = "0" * 64
    else:
        revision.spec["input_schema"] = {"$ref": "#/$defs/missing"}
        revision.spec_hash = canonical_json_hash(revision.spec)
    session = local_import.session
    session.scalar.side_effect = [
        local_import.workspace,
        local_import.member,
        None,
        Tool(id=revision.tool_id, enabled=True),
        revision,
    ]
    session.flush.side_effect = IntegrityError("duplicate", {}, Exception())
    assert bootstrap.main() == 1
    session.rollback.assert_awaited_once()
