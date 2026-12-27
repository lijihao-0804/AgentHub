from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.schemas.mcp_connections import McpConnectionPatchRequest
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.mcp.client import DispatchState, McpCallOutcome, McpCallStatus
from packages.mcp.receipts import McpReceiptConnector
from packages.mcp.runtime import McpActionExecutor, McpToolExecutor
from packages.mcp.strategy import McpWriteStrategy, validate_registration
from packages.tools.actions import ActionRuntime
from packages.tools.contracts import ToolEffect, ToolSourceKind

WS, CONN, WRITE, READ = uuid4(), uuid4(), uuid4(), uuid4()
POLICY = {"forward_idempotency_key": True, "reconcile_tools": {str(WRITE): str(READ)}}
ARGS = {"workspace_id": str(WS), "logical_action_id": "key", "idempotency_key": "key"}
UNKNOWN = McpCallOutcome(McpCallStatus.INDETERMINATE, DispatchState.MAYBE_DISPATCHED)


def revision(read=False, **changes):
    name = "lookup" if read else "pay"
    spec = dict(
        kind="mcp",
        identity=name,
        effect="READ" if read else "WRITE",
        risk_level="LOW" if read else "HIGH",
        approval_policy="NEVER" if read else "ALWAYS",
        input_schema={"type": "object"},
        mcp={"connection_id": str(CONN), "tool_name": name},
    )
    spec.update(changes)
    return Obj(spec=spec, spec_hash=canonical_json_hash(spec))


def answer(**changes):
    body = dict(
        ARGS, found=True, authoritative=True, status="SUCCEEDED", receipt={"value": "sensitive"}
    )
    body.update(changes)
    return McpCallOutcome(
        McpCallStatus.OK, DispatchState.DEFINITE_RESPONSE, data={"structured_content": body}
    )


@pytest.fixture
def setup():
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    result = MagicMock()
    connection = Obj(
        id=CONN,
        endpoint_url="https://example.test/mcp",
        auth_type="NONE",
        enabled=True,
        write_strategy=POLICY,
    )
    result.first.return_value = connection
    result.one_or_none.return_value = Obj(tool_revision_id=WRITE, tool_identity="pay")
    session.execute = AsyncMock(return_value=result)
    session.scalar = AsyncMock(side_effect=[revision(), revision(True)])
    adapter = AsyncMock()
    settings = Obj(mcp_context_trusted_connection_id=None, mcp_tool_result_max_bytes=4096)
    executor = McpToolExecutor(factory, settings=settings, adapter=adapter)
    runtime = ActionRuntime(session_factory=factory, mcp_executor=McpActionExecutor(executor))
    definition = Obj(
        source_kind=ToolSourceKind.MCP,
        effect=ToolEffect.WRITE,
        mcp_connection_id=CONN,
        mcp_tool_name="pay",
        mcp_output_schema=None,
        timeout_seconds=10,
        revision_id=WRITE,
        identity="pay",
    )

    async def run(key="key"):
        return await runtime.execute(
            Obj(workspace_id=WS), definition, {"amount": 1}, idempotency_key=key
        )

    connector = McpReceiptConnector(factory, settings=settings, adapter=adapter)
    return Obj(
        run=run,
        settings=settings,
        connector=connector,
        call=adapter.call_tool,
        connection=connection,
        session=session,
        result=result,
    )


@pytest.mark.asyncio
async def test_receipt_shares_rate_budget_and_preserves_uncertainty(setup):
    setup.settings.mcp_connection_qps = 1
    setup.call.side_effect = [UNKNOWN, answer()]
    assert (await setup.run()).status == "UNKNOWN_OUTCOME"
    setup.call.assert_awaited_once()
    assert setup.call.await_args.kwargs["tool_name"] == "pay"


def test_policy_schema():
    assert McpConnectionPatchRequest().model_dump(exclude_unset=True) == {}
    assert (
        McpConnectionPatchRequest(write_strategy=POLICY).model_dump(mode="json")["write_strategy"]
        == POLICY
    )
    for invalid in (
        {"forward_idempotency_key": "true"},
        {"credential": "x"},
        {"reconcile_tools": POLICY["reconcile_tools"]},
        dict(POLICY, reconcile_tools={WRITE: WRITE}),
    ):
        with pytest.raises(ValidationError):
            McpWriteStrategy.model_validate(invalid)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [{}, {"forward_idempotency_key": True}])
async def test_opt_in_only(setup, policy):
    setup.connection.write_strategy = policy
    setup.call.return_value = UNKNOWN
    assert (await setup.run()).status == "UNKNOWN_OUTCOME"
    setup.call.assert_awaited_once()
    kwargs = setup.call.await_args.kwargs
    assert kwargs["arguments"] == {"amount": 1}
    assert kwargs.get("idempotency_key") == ("key" if policy else None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"authoritative": False},
        {"found": False},
        {"idempotency_key": "other"},
        {"logical_action_id": "other"},
        {"workspace_id": str(uuid4())},
        {"receipt": {}},
        {"status": "NOT_EXECUTED"},
    ],
)
async def test_single_write_then_only_a_bound_read(setup, changes):
    setup.call.side_effect = [UNKNOWN, answer(**changes)]
    result = await setup.run()
    assert result.status == ("UNKNOWN_OUTCOME" if changes else "SUCCEEDED")
    assert "sensitive" not in repr(result)
    write, read = setup.call.await_args_list
    assert write.kwargs["tool_name"] == "pay" and write.kwargs["idempotency_key"] == "key"
    assert read.kwargs["tool_name"] == "lookup" and read.kwargs["arguments"] == ARGS
    assert "idempotency_key" not in read.kwargs


@pytest.mark.asyncio
async def test_no_retry_or_leak_on_timeout(setup):
    setup.call.side_effect = [TimeoutError(), RuntimeError("sensitive")]
    result = await setup.run()
    assert result.status == "UNKNOWN_OUTCOME" and "sensitive" not in repr(result)
    assert [call.kwargs["tool_name"] for call in setup.call.await_args_list] == ["pay", "lookup"]


@pytest.mark.asyncio
async def test_invalid_header_blocks_dispatch(setup):
    assert (await setup.run("bad\nkey")).status == "FAILED"
    setup.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_lookup_requires_matching_approval(setup):
    setup.call.return_value = answer(status="NOT_EXECUTED")
    evidence = await setup.connector.query(**dict(ARGS, workspace_id=WS))
    assert evidence.verified_conclusion == "CONFIRMED_NOT_EXECUTED"
    assert "sensitive" not in repr(evidence)
    setup.result.one_or_none.return_value = None
    assert not (await setup.connector.query(**dict(ARGS, workspace_id=WS))).found
    setup.call.assert_awaited_once()
    assert setup.call.await_args.kwargs["tool_name"] == "lookup"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        revision(),
        revision(True, risk_level="MEDIUM"),
        revision(True, mcp={"connection_id": str(uuid4()), "tool_name": "lookup"}),
        revision(True, mcp={"connection_id": str(CONN), "tool_name": "pay"}),
        None,
    ],
)
async def test_invalid_registration(setup, bad):
    setup.session.scalar.side_effect = [revision(), bad]
    with pytest.raises(AgentHubError):
        await validate_registration(
            setup.session, WS, CONN, McpWriteStrategy.model_validate(POLICY)
        )


@pytest.mark.asyncio
async def test_admin_patch_persists_json_and_can_disable(setup):
    from packages.control_plane.rbac import WORKSPACE_ADMIN
    from packages.mcp.service import McpConnectionService

    context = Obj(workspace_id=str(WS), permissions={WORKSPACE_ADMIN})
    session = setup.session
    session.commit = AsyncMock()
    session.add = MagicMock()
    setup.result.first.return_value = Obj(_mapping={})
    service = McpConnectionService()
    for policy in (POLICY, {}):
        session.scalar.side_effect = [setup.connection, revision(), revision(True)]
        request = McpConnectionPatchRequest(write_strategy=policy)
        await service.patch_connection(
            session, context, CONN, request.model_dump(exclude_unset=True)
        )
        assert setup.connection.write_strategy == request.write_strategy.model_dump(mode="json")
    assert session.commit.await_count == 2
    setup.call.assert_not_awaited()


def test_explicit_reader_map():
    from packages.mcp.receipts import build_mcp_receipt_readers

    assert build_mcp_receipt_readers(MagicMock(), workspace_ids=[]) == {}
    readers = build_mcp_receipt_readers(MagicMock(), workspace_ids=[WS])
    assert set(readers) == {WS}
    assert isinstance(readers[WS], McpReceiptConnector)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        answer(),
        McpCallOutcome(McpCallStatus.FAILED, DispatchState.NOT_DISPATCHED),
        McpCallOutcome(McpCallStatus.TOOL_ERROR, DispatchState.DEFINITE_RESPONSE),
    ],
)
async def test_definite_response_does_not_query(setup, outcome):
    setup.call.return_value = outcome
    assert (await setup.run()).status != "UNKNOWN_OUTCOME"
    setup.call.assert_awaited_once()
