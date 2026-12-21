"""Synthetic RT-02 wiring tests. No DNS, remote I/O or database required."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from apps.api.app import create_app
from apps.api.receipt_connectors import configure_receipt_connectors
from apps.api.routes import approvals
from packages.approvals.receipt_connector import query_action_receipt
from packages.core.config.settings import Settings
from packages.mcp import security


@pytest.fixture
def ledger(monkeypatch):
    workspace = uuid4()
    app = create_app(
        Settings(testing=True).model_copy(
            update={"receipt_endpoints": {workspace: "https://ledger.test/v1"}}
        )
    )
    configure_receipt_connectors(app)
    state = SimpleNamespace(
        app=app,
        workspace=workspace,
        calls=[],
        addresses=("8.8.8.8",),
        status=200,
        body=dict(
            workspace_id=str(workspace),
            logical_action_id="action",
            idempotency_key="key",
            found=True,
            status="SUCCEEDED",
            receipt={"ref": "synthetic"},
        ),
        raw=None,
    )

    async def resolve(host, port):
        assert (host, port) == ("ledger.test", 443)
        return state.addresses

    async def exchange(self, request):
        state.calls.append(request)
        return httpx.Response(
            state.status,
            headers={"Content-Type": "application/json", "Location": "https://other.test"},
            stream=httpx.ByteStream(state.raw or json.dumps(state.body).encode()),
        )

    monkeypatch.setattr(security, "_default_resolver", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", exchange)
    return state


async def lookup(ledger, workspace=None, key="key"):
    return await query_action_receipt(
        ledger.app.state.receipt_connector,
        workspace_id=workspace or ledger.workspace,
        logical_action_id="action",
        idempotency_key=key,
    )


@pytest.mark.asyncio
async def test_configured_route_uses_pinned_get(ledger, monkeypatch):
    app = ledger.app
    app.dependency_overrides[approvals.get_workspace_context] = lambda: object()
    app.state.db_session_factory = MagicMock()
    monkeypatch.setattr(
        approvals.ApprovalService,
        "_receipt_query_details",
        AsyncMock(return_value=("UNKNOWN_OUTCOME", ledger.workspace, "action", "key")),
    )
    monkeypatch.setattr(
        approvals.ApprovalService, "_require_locked_reconcile_permission", AsyncMock()
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.get(
            f"/api/v1/workspaces/{ledger.workspace}/approvals/{uuid4()}/external-receipt"
        )
    assert result.status_code == 200, result.text
    assert result.json()["verified_conclusion"] == "CONFIRMED_SUCCEEDED"
    (request,) = ledger.calls
    assert request.method == "GET"
    assert str(request.url) == "https://8.8.8.8/v1/receipts/key"
    assert request.headers["Host"] == request.extensions["sni_hostname"] == "ledger.test"


@pytest.mark.asyncio
async def test_no_implicit_reader_or_fallback(ledger):
    assert not (await lookup(ledger, uuid4())).found
    assert not (await lookup(ledger, key="..")).found
    ledger.addresses += ("127.0.0.1",)
    assert not (await lookup(ledger)).found
    reader = AsyncMock()
    with pytest.raises(ValueError):
        configure_receipt_connectors(ledger.app, mcp_readers={ledger.workspace: reader})
    ledger.app.state.settings.receipt_endpoints.clear()
    configure_receipt_connectors(ledger.app)
    assert ledger.app.state.receipt_connector is None
    reader.query.side_effect = TimeoutError
    configure_receipt_connectors(ledger.app, mcp_readers={ledger.workspace: reader})
    assert not (await lookup(ledger)).found
    reader.query.assert_awaited_once_with(
        workspace_id=ledger.workspace, logical_action_id="action", idempotency_key="key"
    )
    assert not ledger.calls


@pytest.mark.asyncio
async def test_negative_confirmation_requires_matching_proof(ledger):
    ledger.body["status"] = "NOT_EXECUTED"
    assert (await lookup(ledger)).verified_conclusion == "CONFIRMED_NOT_EXECUTED"
    for field in ("workspace_id", "logical_action_id", "idempotency_key"):
        original = ledger.body[field]
        ledger.body[field] = "wrong"
        assert (await lookup(ledger)).verified_conclusion is None
        ledger.body[field] = original
    ledger.body.update(found=False, status="NOT_FOUND", receipt=None)
    assert (await lookup(ledger)).verified_conclusion is None
    assert [request.method for request in ledger.calls] == ["GET"] * 5


@pytest.mark.parametrize(
    "url",
    [
        "http://ledger.test",
        "https://127.0.0.1",
        "https://[::1]",
        "https://user@ledger.test",
        "https://ledger.test/?secret",
    ],
)
def test_invalid_configuration(ledger, url):
    ledger.app.state.settings.receipt_endpoints[ledger.workspace] = url
    with pytest.raises(ValueError):
        configure_receipt_connectors(ledger.app)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["workspace_id", "logical_action_id", "idempotency_key", "found", "receipt", "status"]
)
async def test_missing_evidence_never_confirms(ledger, field):
    del ledger.body[field]
    assert (await lookup(ledger)).verified_conclusion is None
    assert len(ledger.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,raw",
    [
        (302, None),
        (404, None),
        (503, None),
        (200, b"null"),
        (200, b'{"found":false,"found":true}'),
        pytest.param(200, b"x" * 65537, id="oversized"),
    ],
)
async def test_unverified_response_never_replays(ledger, status, raw):
    ledger.status, ledger.raw = status, raw
    result = await lookup(ledger)
    assert result.external_status == ("NOT_FOUND" if status == 404 else "UNKNOWN")
    assert result.verified_conclusion is None
    assert [request.method for request in ledger.calls] == ["GET"]
